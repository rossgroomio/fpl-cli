"""Tests for the season-to-date league measures (issue #566, slice 1)."""

from __future__ import annotations

import statistics

from fpl_cli.models.league_history import (
    LedgerCaptaincy,
    LedgerLostClaim,
    LedgerPlayer,
    LedgerTransaction,
)
from fpl_cli.services.league_history import LeagueHistoryStore
from fpl_cli.services.league_season import build_league_season
from tests.conftest import make_history_row

# ---------------------------------------------------------------------------
# Local helpers
# ---------------------------------------------------------------------------

# A 4-4-2 eleven, then the bench: keeper, defender, midfielder, forward.
_STARTING = ["GK", "DEF", "DEF", "DEF", "DEF", "MID", "MID", "MID", "MID", "FWD", "FWD"]
_BENCH = ["GK", "DEF", "MID", "FWD"]


def _squad(
    base_code: int,
    *,
    starter_points: int = 2,
    bench_points: int = 0,
    overrides: dict[int, dict] | None = None,
    captain_slot: int | None = 5,
) -> list[LedgerPlayer]:
    """Fifteen players with codes `base_code`..`base_code + 14`.

    Slots 0-10 start, 11-14 sit on the bench. `overrides` changes any field
    of the player in a given slot.
    """
    overrides = overrides or {}
    squad: list[LedgerPlayer] = []
    for slot, position in enumerate(_STARTING + _BENCH):
        starter = slot < 11
        fields: dict = {
            "name": f"P{base_code + slot}",
            "team": "ARS",
            "position": position,
            "code": base_code + slot,
            "points": starter_points if starter else bench_points,
            "contributed": starter,
            "is_captain": slot == captain_slot,
        }
        fields.update(overrides.get(slot, {}))
        squad.append(LedgerPlayer(**fields))
    return squad


def _store(fpl_format: str = "classic") -> LeagueHistoryStore:
    return LeagueHistoryStore("2026-27", fpl_format, 1)  # type: ignore[arg-type]


def _row(gw: int, key: int, *, fpl_format: str = "classic", **kwargs):
    kwargs.setdefault("manager_name", f"M{key}")
    return make_history_row(fpl_format=fpl_format, gameweek=gw, manager_key=key, **kwargs)


def _by_key(result, key: int):
    return next(m for m in result.managers if m.manager_key == key)


# ---------------------------------------------------------------------------
# A 19-manager league
# ---------------------------------------------------------------------------


def _nineteen_manager_scores(gw: int, key: int) -> int:
    """Deterministic scores with ties in them, so draws are exercised."""
    return 40 + (key * 7 + gw * 11) % 23


class TestNineteenManagerLeague:
    def _seed(self, store: LeagueHistoryStore, gameweeks=range(1, 12)) -> None:
        for gw in gameweeks:
            store.append_rows(gw, [
                _row(gw, key, gross_points=_nineteen_manager_scores(gw, key), transfer_cost=0,
                     squad=_squad(key * 100))
                for key in range(1, 20)
            ])

    def test_every_manager_is_measured_over_every_gameweek(self):
        store = _store()
        self._seed(store)

        result = build_league_season(store, 11)

        assert len(result.managers) == 19
        for manager in result.managers:
            assert manager.scores.gameweeks == list(range(1, 12))
            assert manager.all_play.played == 11 * 18

    def test_all_play_matches_a_brute_force_count(self):
        store = _store()
        self._seed(store)

        result = build_league_season(store, 11)

        for manager in result.managers:
            wins = draws = losses = 0
            for gw in range(1, 12):
                mine = _nineteen_manager_scores(gw, manager.manager_key)
                for other in range(1, 20):
                    if other == manager.manager_key:
                        continue
                    theirs = _nineteen_manager_scores(gw, other)
                    wins += mine > theirs
                    draws += mine == theirs
                    losses += mine < theirs
            assert (manager.all_play.wins, manager.all_play.draws, manager.all_play.losses) == (
                wins, draws, losses,
            )
        total_wins = sum(m.all_play.wins for m in result.managers)
        total_losses = sum(m.all_play.losses for m in result.managers)
        assert total_wins == total_losses

    def test_the_order_does_not_depend_on_the_order_rows_were_written(self):
        forward, backward = _store(), LeagueHistoryStore("2026-27", "classic", 2)
        for gw in range(1, 4):
            rows = [
                _row(gw, key, gross_points=50, transfer_cost=0) for key in range(1, 20)
            ]
            forward.append_rows(gw, rows)
            backward.append_rows(gw, [
                r.model_copy(update={"league_id": 2}) for r in reversed(rows)
            ])

        a = [m.manager_key for m in build_league_season(forward, 3).managers]
        b = [m.manager_key for m in build_league_season(backward, 3).managers]

        assert a == b == list(range(1, 20)), "level managers fall back to the key"


# ---------------------------------------------------------------------------
# Score spread
# ---------------------------------------------------------------------------


class TestScoreSpread:
    def test_spread_is_measured_net_of_hits(self):
        store = _store()
        for gw, (gross, cost) in enumerate([(60, 4), (40, 0), (80, 8)], start=1):
            store.append_rows(gw, [_row(gw, 1, gross_points=gross, transfer_cost=cost)])

        scores = _by_key(build_league_season(store, 3), 1).scores

        assert scores.gameweeks == [1, 2, 3]
        assert scores.mean == round(statistics.fmean([56, 40, 72]), 1)
        assert (scores.best.gameweek, scores.best.points) == (3, 72)
        assert (scores.worst.gameweek, scores.worst.points) == (2, 40)
        assert scores.stdev == round(statistics.pstdev([56, 40, 72]), 1)

    def test_an_unknown_row_is_no_score_and_is_named_as_that_managers_gap(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=50), _row(1, 2, gross_points=60)])
        store.append_rows(2, [
            _row(2, 1, gross_points=30, capture_status="unknown"),
            _row(2, 2, gross_points=60),
        ])

        result = build_league_season(store, 2)
        alice = _by_key(result, 1)

        assert alice.scores.gameweeks == [1]
        assert alice.unmeasured_gameweeks == [2]
        assert alice.all_play.played == 1, "the unknown gameweek pairs her with nobody"
        assert _by_key(result, 2).all_play.played == 1
        assert any("M1: no score was measured in GW2" in q for q in result.qualifiers)

    def test_an_uncaptured_gameweek_is_named_once_and_never_scored_as_zero(self):
        store = _store()
        for gw in (1, 3):
            store.append_rows(gw, [_row(gw, 1, gross_points=50)])

        result = build_league_season(store, 3)
        alice = _by_key(result, 1)

        assert alice.scores.gameweeks == [1, 3]
        assert alice.scores.worst.points == 50
        assert alice.unmeasured_gameweeks == [], "a league-wide gap is not repeated per manager"
        assert result.gaps.uncaptured == [2]
        assert any(q.startswith("GW2 was never captured") for q in result.qualifiers)


# ---------------------------------------------------------------------------
# Squad measures
# ---------------------------------------------------------------------------


class TestBenchLosses:
    def test_a_bench_player_who_outscored_a_starter_is_points_left_behind(self):
        store = _store()
        # Bench midfielder (slot 13) scored 9; the weakest starting midfielder 2.
        squad = _squad(100, overrides={13: {"points": 9}})
        store.append_rows(1, [_row(1, 1, gross_points=24, squad=squad)])

        bench = _by_key(build_league_season(store, 1), 1).bench

        assert bench.points == 7
        assert bench.gameweeks == [1]
        assert (bench.worst.gameweek, bench.worst.points) == (1, 7)

    def test_bench_boost_leaves_nothing_on_the_bench(self):
        store = _store()
        squad = _squad(100, overrides={
            slot: {"points": 9, "contributed": True, "is_bench_boost_player": True}
            for slot in range(11, 15)
        })
        store.append_rows(1, [_row(1, 1, gross_points=58, squad=squad, active_chip="bboost")])

        bench = _by_key(build_league_season(store, 1), 1).bench

        assert bench.points == 0
        assert bench.gameweeks == [1], "a measured zero, not a gap"
        assert bench.worst is None

    def test_the_armband_stays_where_it_was(self):
        """A captain who played is held in the eleven, as the recap holds him."""
        store = _store()
        # Captain is a 0-point forward; the bench forward scored 5.
        squad = _squad(100, captain_slot=9, overrides={9: {"points": 0}, 14: {"points": 5}})
        store.append_rows(1, [_row(
            1, 1, gross_points=20, squad=squad,
            captain=LedgerCaptaincy(name="P109", code=109, points=0, played=True),
        )])

        bench = _by_key(build_league_season(store, 1), 1).bench

        # The bench forward replaces the other starting forward (2 points), not
        # the captain: 5 - 2.
        assert bench.points == 3

    def test_a_draft_squad_with_an_unmatched_player_is_not_measured(self):
        store = _store("draft")
        squad = _squad(100, captain_slot=None, overrides={
            3: {"points": 0, "unmatched": True, "code": None},
            13: {"points": 9},
        })
        store.append_rows(1, [_row(1, 1, fpl_format="draft", gross_points=20, squad=squad,
                                   lost_claims=[])])

        manager = _by_key(build_league_season(store, 1), 1)

        assert manager.bench.gameweeks == []
        assert manager.keeper.gameweeks == []
        assert manager.players.gameweeks == []
        assert manager.players.unresolved == 1
        assert manager.players.used == 14

    def test_a_coarse_row_counts_its_score_but_not_its_squad(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=50, tier="coarse")])

        result = build_league_season(store, 1)
        alice = _by_key(result, 1)

        assert alice.scores.gameweeks == [1]
        assert alice.bench.gameweeks == []
        assert result.gaps.coarse == [1]
        assert any("headline numbers only" in q for q in result.qualifiers)


class TestKeeperChoice:
    def test_the_benched_keeper_outscoring_the_starter_is_counted(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=20, squad=_squad(
            100, overrides={0: {"points": 1}, 11: {"points": 6}},
        ))])
        store.append_rows(2, [_row(2, 1, gross_points=20, squad=_squad(
            100, overrides={0: {"points": 6}, 11: {"points": 1}},
        ))])

        keeper = _by_key(build_league_season(store, 2), 1).keeper

        assert keeper.gameweeks == [1, 2]
        assert keeper.started_points == 7
        assert keeper.benched_points == 7
        assert keeper.benched_outscored == 1
        assert keeper.bench_keeper_came_on == 0

    def test_an_auto_subbed_keeper_still_counts_as_the_one_benched(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=20, squad=_squad(100, overrides={
            0: {"points": 0, "contributed": False, "auto_sub_out": True},
            11: {"points": 3, "contributed": True, "auto_sub_in": True},
        }))])

        keeper = _by_key(build_league_season(store, 1), 1).keeper

        assert (keeper.started_points, keeper.benched_points) == (0, 3)
        assert keeper.benched_outscored == 1
        assert keeper.bench_keeper_came_on == 1


class TestPlayersUsed:
    def test_distinct_players_across_gameweeks_and_low_returning_starters(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=20, squad=_squad(100))])
        # One new player in slot 6 (code 999), who blanked; and one starter on 1.
        store.append_rows(2, [_row(2, 1, gross_points=20, squad=_squad(100, overrides={
            6: {"code": 999, "points": 0}, 7: {"points": 1},
        }))])

        players = _by_key(build_league_season(store, 2), 1).players

        assert players.used == 16
        assert players.starts == 22
        assert players.low_return_starts == 2

    def test_a_starter_subbed_out_is_not_a_low_return_start(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=20, squad=_squad(100, overrides={
            3: {"points": 0, "contributed": False, "auto_sub_out": True},
            12: {"points": 4, "contributed": True, "auto_sub_in": True},
        }))])

        players = _by_key(build_league_season(store, 1), 1).players

        assert players.starts == 10
        assert players.low_return_starts == 0


# ---------------------------------------------------------------------------
# Draft-only measures
# ---------------------------------------------------------------------------


def _draft_row(gw: int, key: int, squad: list[LedgerPlayer], **kwargs):
    kwargs.setdefault("lost_claims", [])
    return _row(gw, key, fpl_format="draft", gross_points=20, squad=squad, **kwargs)


class TestOwnershipSpells:
    def test_a_player_dropped_and_claimed_by_a_rival_has_two_spells(self):
        store = _store("draft")
        a1 = _squad(100, captain_slot=None)
        b1 = _squad(200, captain_slot=None)
        # GW2: A drops code 105 (slot 5); B picks him up in slot 5.
        a2 = _squad(100, captain_slot=None, overrides={5: {"code": 300, "name": "P300"}})
        b2 = _squad(200, captain_slot=None, overrides={5: {"code": 105, "name": "P105"}})
        store.append_rows(1, [_draft_row(1, 1, a1), _draft_row(1, 2, b1)])
        store.append_rows(2, [_draft_row(2, 1, a2), _draft_row(2, 2, b2)])
        store.append_rows(3, [_draft_row(3, 1, a2), _draft_row(3, 2, b2)])

        result = build_league_season(store, 3)
        player = next(p for p in result.ownership if p.code == 105)

        assert [(s.manager_key, s.first_gameweek, s.last_gameweek) for s in player.spells] == [
            (1, 1, 1), (2, 2, 3),
        ]
        assert result.ownership[0].code == 105, "the most-traded player comes first"

    def test_an_uncaptured_gameweek_does_not_break_a_spell(self):
        store = _store("draft")
        store.append_rows(1, [_draft_row(1, 1, _squad(100, captain_slot=None))])
        store.append_rows(3, [_draft_row(3, 1, _squad(100, captain_slot=None))])

        result = build_league_season(store, 3)
        spell = next(p for p in result.ownership if p.code == 100).spells

        assert [(s.first_gameweek, s.last_gameweek, s.gameweeks_observed) for s in spell] == [
            (1, 3, 2),
        ]

    def test_classic_has_no_ownership_or_claims(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=50, squad=_squad(100))])

        result = build_league_season(store, 1)

        assert result.ownership is None
        assert result.contested_claims is None


class TestContestedClaims:
    def test_a_lost_claim_is_paired_with_the_move_that_beat_it(self):
        store = _store("draft")
        won = LedgerTransaction(
            player_in="Target", player_in_team="CHE", player_in_code=777,
            player_out="P105", player_out_team="ARS", player_out_code=105,
        )
        lost = [
            LedgerLostClaim(
                player_in="Target", player_in_team="CHE", player_in_code=777,
                player_out="P205", player_out_team="ARS", player_out_code=205, priority=1,
            ),
        ]
        lost_too = [lost[0].model_copy(update={"priority": 2})]
        store.append_rows(1, [
            _draft_row(1, 1, _squad(100, captain_slot=None), transactions=[won]),
            _draft_row(1, 2, _squad(200, captain_slot=None), lost_claims=lost),
            _draft_row(1, 3, _squad(300, captain_slot=None), lost_claims=lost_too),
        ])

        claims = build_league_season(store, 1).contested_claims

        assert len(claims) == 1
        claim = claims[0]
        assert (claim.gameweek, claim.code, claim.winner_manager_key) == (1, 777, 1)
        assert [(c.manager_key, c.priority) for c in claim.losers] == [(2, 1), (3, 2)]
        assert claim.claimants == 3

    def test_a_contest_whose_winner_was_not_recorded_still_counts(self):
        store = _store("draft")
        lost = [LedgerLostClaim(
            player_in="Target", player_in_team="CHE", player_in_code=777,
            player_out="P205", player_out_team="ARS", player_out_code=205, priority=1,
        )]
        store.append_rows(1, [
            _draft_row(1, 1, [], capture_status="unknown", lost_claims=None),
            _draft_row(1, 2, _squad(200, captain_slot=None), lost_claims=lost),
        ])

        claim = build_league_season(store, 1).contested_claims[0]

        assert claim.winner_manager_key is None
        assert claim.claimants == 1

    def test_a_gameweek_without_recorded_claims_is_named(self):
        store = _store("draft")
        store.append_rows(1, [_draft_row(1, 1, _squad(100, captain_slot=None), lost_claims=None)])

        result = build_league_season(store, 1)

        assert result.gaps.claims_unrecorded == [1]
        assert any("no record of lost claims" in q for q in result.qualifiers)


def test_an_empty_partition_says_there_is_nothing_to_measure():
    result = build_league_season(_store(), 0)

    assert not result.has_records
    assert result.qualifiers and "nothing to measure" in result.qualifiers[0]


def test_bench_losses_are_labelled_as_hindsight():
    store = _store()
    store.append_rows(1, [_row(1, 1, gross_points=50, squad=_squad(100))])

    result = build_league_season(store, 1)

    assert any(q.startswith("Points left on the bench are hindsight") for q in result.qualifiers)



class TestContestedClaimRules:
    """The recap's race rules (`contested_draft_claims`), held on ledger rows."""

    @staticmethod
    def _claim(priority, kind="w"):
        return LedgerLostClaim(
            player_in="Target", player_in_team="CHE", player_in_code=777,
            player_out="X", player_out_team="ARS", player_out_code=1,
            priority=priority, kind=kind,
        )

    @staticmethod
    def _move(kind="w"):
        return LedgerTransaction(
            player_in="Target", player_in_team="CHE", player_in_code=777,
            player_out="P105", player_out_team="ARS", player_out_code=105, kind=kind,
        )

    def test_several_lost_claims_on_one_player_name_the_manager_once_at_best_priority(self):
        store = _store("draft")
        store.append_rows(1, [
            _draft_row(1, 1, _squad(100, captain_slot=None), transactions=[self._move()]),
            _draft_row(1, 2, _squad(200, captain_slot=None),
                       lost_claims=[self._claim(3), self._claim(1)]),
        ])

        claim = build_league_season(store, 1).contested_claims[0]

        assert [(c.manager_key, c.priority) for c in claim.losers] == [(2, 1)]
        assert claim.claimants == 2

    def test_the_winner_is_never_also_beaten(self):
        """Lost the waiver, then signed him as a free agent: no race."""
        store = _store("draft")
        store.append_rows(1, [
            _draft_row(1, 1, _squad(100, captain_slot=None),
                       transactions=[self._move("f")], lost_claims=[self._claim(1)]),
        ])

        assert build_league_season(store, 1).contested_claims == []

    def test_the_accepted_move_matching_the_beaten_kind_wins(self):
        store = _store("draft")
        store.append_rows(1, [
            _draft_row(1, 1, _squad(100, captain_slot=None), transactions=[self._move("f")]),
            _draft_row(1, 2, _squad(200, captain_slot=None), transactions=[self._move("w")]),
            _draft_row(1, 3, _squad(300, captain_slot=None), lost_claims=[self._claim(1)]),
        ])

        claim = build_league_season(store, 1).contested_claims[0]

        assert claim.winner_manager_key == 2


class TestReviewGaps:
    """The two gaps from the #573 review."""

    def test_a_manager_with_no_row_in_a_captured_gameweek_is_named_as_unmeasured(self):
        """The recap records only the first standings page of a large league,
        so a manager can be missing from one gameweek's rows altogether."""
        store = _store()
        for gw in (1, 3):
            store.append_rows(gw, [_row(gw, 1, gross_points=50), _row(gw, 2, gross_points=60)])
        store.append_rows(2, [_row(2, 1, gross_points=50)])

        result = build_league_season(store, 3)
        absent = _by_key(result, 2)

        assert absent.scores.gameweeks == [1, 3]
        assert absent.unmeasured_gameweeks == [2]
        assert any(q.startswith("M2: no score was measured in GW2") for q in result.qualifiers)
        assert _by_key(result, 1).unmeasured_gameweeks == []

    def test_a_gameweek_that_reached_nobody_is_not_repeated_per_manager(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=50), _row(1, 2, gross_points=60)])
        store.append_rows(2, [
            _row(2, 1, capture_status="unknown"), _row(2, 2, capture_status="unknown"),
        ])
        store.append_rows(3, [_row(3, 1, gross_points=50), _row(3, 2, gross_points=60)])

        result = build_league_season(store, 3)

        assert result.gaps.unreached == [2]
        assert all(m.unmeasured_gameweeks == [] for m in result.managers)

    def test_a_starter_with_no_fixture_is_not_a_low_return_start(self):
        store = _store()
        # Five starters whose clubs blanked, and a bench that blanks too, so
        # none of them could be replaced.
        store.append_rows(1, [_row(1, 1, gross_points=12, squad=_squad(100, overrides={
            slot: {"points": 0, "had_fixture": False} for slot in (1, 2, 5, 6, 9)
        }))])

        players = _by_key(build_league_season(store, 1), 1).players

        assert players.starts == 6
        assert players.no_fixture_starts == 5
        assert players.low_return_starts == 0

    def test_a_starter_with_a_fixture_who_blanked_still_counts(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=20, squad=_squad(100, overrides={
            1: {"points": 0, "had_fixture": True},
        }))])

        players = _by_key(build_league_season(store, 1), 1).players

        assert (players.starts, players.low_return_starts, players.no_fixture_starts) == (11, 1, 0)


class TestReviewFollowUps:
    def test_all_play_compares_net_scores(self):
        """60 gross with a 12-point hit loses to a clean 50."""
        store = _store()
        store.append_rows(1, [
            _row(1, 1, gross_points=60, transfer_cost=12),
            _row(1, 2, gross_points=50, transfer_cost=0),
        ])

        result = build_league_season(store, 1)

        assert (_by_key(result, 1).all_play.wins, _by_key(result, 1).all_play.losses) == (0, 1)
        assert (_by_key(result, 2).all_play.wins, _by_key(result, 2).all_play.losses) == (1, 0)

    def test_two_managers_sharing_a_name_stay_two(self):
        store = _store()
        store.append_rows(1, [
            _row(1, 1, manager_name="Sam", gross_points=60),
            _row(1, 2, manager_name="Sam", gross_points=50),
        ])

        result = build_league_season(store, 1)

        assert sorted(m.manager_key for m in result.managers) == [1, 2]
        assert _by_key(result, 1).all_play.wins == 1

    def test_one_gameweek_has_no_standard_deviation(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=50)])

        assert _by_key(build_league_season(store, 1), 1).scores.stdev is None

    def test_a_free_hit_squad_is_left_out_of_players_used(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=20, squad=_squad(100))])
        store.append_rows(2, [_row(2, 1, gross_points=20, squad=_squad(500),
                                   active_chip="freehit")])
        store.append_rows(3, [_row(3, 1, gross_points=20, squad=_squad(100))])

        players = _by_key(build_league_season(store, 3), 1).players

        assert players.used == 15
        assert players.squad_gameweeks == [1, 3]
        assert players.free_hit_gameweeks == [2]
        assert players.gameweeks == [1, 2, 3], "the Free Hit week's starters still count"

    def test_a_coarse_only_manager_has_no_bench_or_players_figure(self):
        store = _store()
        store.append_rows(1, [_row(1, 1, gross_points=50, tier="coarse")])

        manager = _by_key(build_league_season(store, 1), 1)

        assert manager.bench.points is None
        assert manager.players.used is None

    def test_contested_claims_use_the_current_name_after_a_rename(self):
        store = _store("draft")
        lost = [LedgerLostClaim(
            player_in="Target", player_in_team="CHE", player_in_code=777,
            player_out="X", player_out_team="ARS", player_out_code=1, priority=1,
        )]
        won = [LedgerTransaction(
            player_in="Target", player_in_team="CHE", player_in_code=777,
            player_out="P105", player_out_team="ARS", player_out_code=105,
        )]
        store.append_rows(1, [
            _draft_row(1, 1, _squad(100, captain_slot=None), transactions=won, manager_name="Old"),
            _draft_row(1, 2, _squad(200, captain_slot=None), lost_claims=lost),
        ])
        store.append_rows(2, [
            _draft_row(2, 1, _squad(100, captain_slot=None), manager_name="New"),
            _draft_row(2, 2, _squad(200, captain_slot=None)),
        ])

        claim = build_league_season(store, 2).contested_claims[0]

        assert claim.winner_manager_name == "New"

    def test_squad_places_with_no_code_are_named_beside_the_ownership(self):
        store = _store("draft")
        squad = _squad(100, captain_slot=None, overrides={3: {"code": None}})
        store.append_rows(1, [_draft_row(1, 1, squad)])

        result = build_league_season(store, 1)

        assert any("hold a player with no code" in q for q in result.qualifiers)

    def test_an_unknown_rows_claims_are_unknown_not_absent(self):
        store = _store("draft")
        store.append_rows(1, [
            _draft_row(1, 1, _squad(100, captain_slot=None)),
            _draft_row(1, 2, [], capture_status="unknown", lost_claims=None),
        ])

        assert build_league_season(store, 1).gaps.claims_unrecorded == [1]


def test_contested_claims_agree_with_the_recap():
    """The same races the recap's Most Contested reads, on random drafts.

    Each player's claims share one kind, the case the two are meant to agree
    on: where accepted moves of different kinds compete, the recap breaks the
    tie on standings order and this on the manager key.
    """
    import random

    from fpl_cli.cli._league_recap_types import contested_draft_claims

    rng = random.Random(566)
    races = 0
    for trial in range(200):
        store = LeagueHistoryStore("2026-27", "draft", 1000 + trial)
        managers = list(range(1, rng.randint(3, 8)))
        rows, recap = [], []
        for key in managers:
            lost, moves = [], []
            for code in rng.sample(range(700, 706), rng.randint(0, 3)):
                claim = dict(player_in=f"T{code}", player_in_team="CHE", player_in_code=code,
                             player_out="X", player_out_team="ARS", player_out_code=1,
                             kind="w", priority=rng.randint(1, 3))
                if rng.random() < 0.3:
                    moves.append(LedgerTransaction(**{k: v for k, v in claim.items()
                                                      if k != "priority"}))
                else:
                    lost.append(LedgerLostClaim(**claim))
            rows.append(_draft_row(1, key, _squad(key * 100, captain_slot=None),
                                   transactions=moves, lost_claims=lost, league_id=1000 + trial))
            recap.append({
                "manager_name": f"M{key}",
                "transactions": [m.model_dump() for m in moves],
                "lost_claims": [c.model_dump() for c in lost],
            })
        store.append_rows(1, rows)

        ours = {
            (c.code, c.winner_manager_name, tuple(sorted(loser.manager_name for loser in c.losers)))
            for c in build_league_season(store, 1).contested_claims
        }
        theirs = {
            (c.get("player_code"), c["winner"], tuple(sorted(loser["manager_name"]
                                                             for loser in c["losers"])))
            for c in contested_draft_claims(recap)  # type: ignore[arg-type]
        }
        assert ours == theirs, f"trial {trial}"
        races += len(ours)
    assert races > 100, "the random drafts must actually produce races to compare"
