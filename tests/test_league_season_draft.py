"""Tests for the measures against the draft (issue #566, slice 4)."""

from __future__ import annotations

import json

from fpl_cli.models.league_history import LedgerPlayer, LedgerTransaction
from fpl_cli.services.league_history import LeagueHistoryStore
from fpl_cli.services.league_history_drafts import draft_snapshot_path, lost_draft_path
from fpl_cli.services.league_season import build_league_season, serialize_manager_season
from fpl_cli.services.league_season_draft import (
    DraftElement,
    ListedDraft,
    best_eleven,
    serialize_draft_window,
)
from tests.conftest import make_history_row

SEASON = "2026-27"
LEAGUE = 1
_POSITIONS = ["GK", *["DEF"] * 4, *["MID"] * 4, *["FWD"] * 2, "GK", "DEF", "MID", "FWD"]

# Manager keys are league-entry ids; the picks name site-wide entry ids, which
# differ, so a join on the wrong one finds nobody.
ENTRY = {1: 5001, 2: 5002}
# Draft element id = code + 50000, so a join on the wrong id finds nobody.
_OFFSET = 50000


def _position(code: int) -> str:
    return _POSITIONS[code % 100] if code % 100 < 15 else "MID"


def _elements(codes: set[int]) -> dict[int, DraftElement]:
    return {
        code + _OFFSET: DraftElement(code=code, name=f"P{code}", team="ARS", position=_position(code))
        for code in codes
    }


def _save_draft(draft_id: int, event: int, squads: dict[int, list[int]]) -> None:
    rows = []
    index = 0
    for slot in range(15):
        for key in (1, 2):
            index += 1
            rows.append({
                "draft": draft_id, "index": index, "round": slot + 1, "pick": index,
                "entry": ENTRY[key], "element": squads[key][slot] + _OFFSET,
                "was_auto": False, "choice_time": None,
            })
    path = draft_snapshot_path(SEASON, LEAGUE, draft_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "choices": rows, "league_draft": {"id": draft_id, "event": event},
    }), encoding="utf-8")


class _League:
    def __init__(self, gameweeks: int = 4) -> None:
        self.store = LeagueHistoryStore(SEASON, "draft", LEAGUE)
        self.gameweeks = range(1, gameweeks + 1)
        self.squads = {1: list(range(100, 115)), 2: list(range(200, 215))}
        self.table: dict[tuple[int, int], int] = {}
        self.codes = set(range(100, 115)) | set(range(200, 215)) | set(range(900, 920))
        self.moves: dict[tuple[int, int], tuple[int, int]] = {}
        self.redraft: tuple[int, dict[int, list[int]]] | None = None

    def pts(self, gw: int, code: int) -> int:
        return self.table.get((gw, code), 1)

    def build(
        self,
        *,
        elements: str | None = "all",
        points: str | None = "all",
        coarse: frozenset[tuple[int, int]] = frozenset(),
        uncoded: frozenset[tuple[int, int, int]] = frozenset(),
        unmapped: frozenset[int] = frozenset(),
        bad_weeks: frozenset[int] = frozenset(),
        squad_overrides: dict[tuple[int, int], list[int]] | None = None,
        listed: list[ListedDraft] | None = None,
        listed_unavailable: bool = False,
    ):
        """Write the ledger and measure it.

        `coarse` is `(gameweek, manager)` rows with no recorded squad; `uncoded` is
        `(gameweek, manager, code)` squad players the ledger could not match to a code;
        `unmapped` is managers whose rows carry no entry id; `bad_weeks` are
        gameweeks whose points file disagrees with the ledger.
        """
        squads = {k: list(v) for k, v in self.squads.items()}
        for gw in self.gameweeks:
            if self.redraft and gw == self.redraft[0]:
                squads = {k: list(v) for k, v in self.redraft[1].items()}
            rows = []
            for key in (1, 2):
                txns = []
                if (gw, key) in self.moves:
                    code_in, code_out = self.moves[gw, key]
                    squads[key][squads[key].index(code_out)] = code_in
                    txns.append(LedgerTransaction(
                        player_in=f"P{code_in}", player_in_team="CHE", player_in_code=code_in,
                        player_out=f"P{code_out}", player_out_team="ARS",
                        player_out_code=code_out, kind="w",
                    ))
                held = (squad_overrides or {}).get((gw, key), squads[key])
                entry_id = None if key in unmapped else ENTRY[key]
                if (gw, key) in coarse:
                    rows.append(make_history_row(
                        fpl_format="draft", gameweek=gw, manager_key=key, manager_name=f"M{key}",
                        entry_id=entry_id, gross_points=40, tier="coarse", squad=[],
                        transactions=[], lost_claims=[],
                    ))
                    continue
                rows.append(make_history_row(
                    fpl_format="draft", gameweek=gw, manager_key=key, manager_name=f"M{key}",
                    entry_id=entry_id, gross_points=40, transactions=txns, lost_claims=[],
                    squad=[
                        LedgerPlayer(
                            name=f"P{c}", team="ARS", position=_position(c),
                            code=None if (gw, key, c) in uncoded else c,
                            unmatched=(gw, key, c) in uncoded,
                            points=self.pts(gw, c), contributed=slot < 11,
                        )
                        for slot, c in enumerate(held)
                    ],
                ))
            self.store.append_rows(gw, rows)
        swap_points = (
            {
                gw: {c: (99 if gw in bad_weeks else self.pts(gw, c)) for c in self.codes}
                for gw in self.gameweeks
            }
            if points == "all" else None
        )
        return build_league_season(
            self.store, self.gameweeks[-1], swap_points=swap_points,
            draft_elements=_elements(self.codes) if elements == "all" else None,
            draft_elements_unavailable=elements is None,
            listed_drafts=listed,
            listed_drafts_unavailable=listed_unavailable,
        )


def _hold(result, key: int = 1):
    return next(m for m in result.managers if m.manager_key == key).draft_hold


class TestBestEleven:
    def test_picks_the_best_valid_formation(self):
        players = [("GK", 2), ("GK", 9), *[("DEF", 1)] * 5, *[("MID", 5)] * 5, *[("FWD", 8)] * 3]

        total, chosen = best_eleven(players)  # type: ignore[misc]

        # One keeper (the 9), three defenders, then 3-4-3 or 3-5-2: 9+3+25+16 beats 9+3+20+24.
        assert total == 9 + 3 + 20 + 24
        assert len(chosen) == 11

    def test_no_keeper_is_no_eleven(self):
        assert best_eleven([("DEF", 5)] * 15) is None


class TestDraftAndHold:
    def test_a_manager_who_never_moved_matches_their_draft(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        result = league.build()

        hold = _hold(result)
        assert hold.gameweeks == [1, 2, 3, 4]
        assert hold.difference == 0
        assert hold.drafted_points == hold.held_points == 11 * 4

    def test_a_move_that_brings_in_a_scorer_beats_the_draft(self):
        league = _League()
        _save_draft(1, 1, league.squads)
        league.moves[3, 1] = (900, 105)
        league.table.update({(3, 900): 10, (4, 900): 6})

        hold = _hold(league.build())

        assert hold.difference == (10 - 1) + (6 - 1)

    def test_a_redraft_starts_a_fresh_baseline(self):
        league = _League()
        _save_draft(1, 1, league.squads)
        new = {1: [*range(100, 105), *range(905, 915)], 2: list(range(200, 215))}
        _save_draft(2, 3, new)
        league.redraft = (3, new)
        league.table.update({(3, 905): 20})

        result = league.build()

        windows = [w for w in result.draft.windows if w.problem is None]
        assert [(w.first_gameweek, w.last_gameweek) for w in windows] == [(1, 2), (3, 4)]
        # Measured against the redraft from GW3, so holding the new squad is no gain.
        assert _hold(result).difference == 0

    def test_a_lost_draft_is_named_not_measured(self):
        league = _League()
        marker = lost_draft_path(SEASON, LEAGUE, 1)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"draft_id": 1, "league_draft": {"id": 1, "event": 1}}),
                          encoding="utf-8")

        result = league.build()

        assert result.draft.windows[0].problem == "its picks were gone before any were saved"
        assert _hold(result).difference is None
        assert any("isn't measured" in q for q in result.qualifiers)

    def test_no_draft_recorded_says_so(self):
        result = _League().build()

        assert result.draft.drafts_recorded is False
        assert _hold(result).difference is None
        assert any("No draft is recorded" in q for q in result.qualifiers)

    def test_no_player_list_names_every_draft(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        result = league.build(elements=None)

        assert "player list could not be read" in (result.draft.windows[0].problem or "")
        assert _hold(result).difference is None

    def test_no_points_measures_nothing_and_scores_no_zero(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        result = league.build(points=None)

        assert _hold(result).difference is None
        window = result.draft.windows[0]
        assert window.undrafted_points is None
        # The round table is as unmeasured as the rest: no rounds of zeros.
        assert window.problem == "the player points could not be fetched"
        assert window.rounds == [] and window.picks == []
        assert any("isn't measured: the player points could not be fetched" in q
                   for q in result.qualifiers)

    def test_the_manager_payload_carries_draft_hold(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        payload = serialize_manager_season(league.build().managers[0])

        assert payload["draft_hold"]["difference"] == 0


class TestRoundsAndUndrafted:
    def test_points_by_round_and_the_round_best(self):
        league = _League()
        _save_draft(1, 1, league.squads)
        # 205 is Bob's sixth pick (round 6); he scores 30 in GW2.
        league.table.update({(2, 205): 31})

        window = league.build().draft.windows[0]

        round6 = next(r for r in window.rounds if r.round == 6)
        assert round6.points == 4 + 4 + 30
        assert round6.best is not None and round6.best.code == 205
        assert round6.best.manager_name == "M2"
        assert round6.best.held_points == 31 + 3

    def test_held_points_count_only_while_the_drafter_held_him(self):
        league = _League()
        _save_draft(1, 1, league.squads)
        league.moves[3, 1] = (900, 105)

        window = league.build().draft.windows[0]

        pick = next(p for p in window.picks if p.code == 105)
        assert pick.points == 4
        assert pick.held_gameweeks == [1, 2]
        assert pick.held_points == 2

    def test_the_best_undrafted_eleven_comes_from_nobody_drafted(self):
        league = _League()
        _save_draft(1, 1, league.squads)
        league.table.update({(1, 905): 50})

        window = league.build().draft.windows[0]

        codes = {p.code for p in window.undrafted_xi}
        assert len(codes) == 11
        assert 905 in codes
        assert not codes & (set(range(100, 115)) | set(range(200, 215)))

    def test_a_pick_naming_an_unknown_player_is_counted(self):
        league = _League()
        squads = {1: list(range(100, 115)), 2: list(range(200, 215))}
        _save_draft(1, 1, squads)
        path = draft_snapshot_path(SEASON, LEAGUE, 1)
        body = json.loads(path.read_text())
        body["choices"][0]["element"] = 1
        path.write_text(json.dumps(body))

        result = league.build()

        window = result.draft.windows[0]
        assert window.unplaced_picks == 1
        # Alice is a pick short, so she has no draft-and-hold; Bob still does.
        assert _hold(result, 1).difference is None
        assert _hold(result, 2).difference == 0
        assert serialize_draft_window(window)["unplaced_picks"] == 1


class TestWindowsThatCannotBeMeasured:
    def test_a_window_with_no_usable_gameweek_is_named_not_printed_as_zeros(self):
        league = _League()
        _save_draft(1, 1, league.squads)
        new = {1: [*range(100, 105), *range(905, 915)], 2: list(range(200, 215))}
        _save_draft(2, 4, new)
        league.redraft = (4, new)

        # GW4, the redraft's only gameweek, is the one whose file disagrees.
        result = league.build(bad_weeks=frozenset({4}))

        first, second = result.draft.windows
        assert first.problem is None and first.gameweeks == [1, 2, 3]
        assert (second.first_gameweek, second.last_gameweek) == (4, 4)
        assert second.problem == "none of its gameweeks has points that can be used"
        assert second.rounds == [] and second.picks == [] and second.skipped == [4]
        assert any("GW4-GW4) isn't measured" in q for q in result.qualifiers)

    def test_a_week_set_aside_leaves_every_figure_over_the_same_weeks(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        result = league.build(bad_weeks=frozenset({2}))

        window = result.draft.windows[0]
        assert window.gameweeks == [1, 3, 4] and window.skipped == [2]
        # Three measured weeks of 1 point each, everywhere.
        assert all(r.points == 3 * r.picks for r in window.rounds)
        assert all(p.points == 3 and p.held_gameweeks == [1, 3, 4] for p in window.picks)
        assert _hold(result).gameweeks == [1, 3, 4]
        assert _hold(result).skipped == [2]
        assert _hold(result).drafted_points == _hold(result).held_points == 33

    def test_a_draft_none_of_whose_picks_can_be_placed_is_named(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        result = league.build(unmapped=frozenset({1, 2}))

        window = result.draft.windows[0]
        assert window.problem == "none of its picks could be placed on a manager and a player"
        assert window.unplaced_picks == 30
        assert window.undrafted_xi == []

    def test_a_draft_that_started_before_the_ledger_is_not_second_guessed(self):
        # The picks are what the managers drafted a month before the ledger began, so
        # most are long gone from the squads it recorded: not a sign of the wrong list.
        league = _League()
        league.gameweeks = range(3, 5)
        league.squads = {1: list(range(900, 915)), 2: list(range(200, 215))}
        _save_draft(1, 1, {1: list(range(100, 115)), 2: list(range(200, 215))})

        window = league.build().draft.windows[0]

        assert window.problem is None
        assert window.first_gameweek == 3


class TestPicksReadAgainstTheWrongPlayers:
    def test_picks_most_of_which_are_in_no_recorded_squad_are_not_measured(self):
        league = _League()
        league.codes |= set(range(300, 330))
        # Saved picks naming players neither manager went on to hold: what the right
        # ids read through another season's player list would look like.
        _save_draft(1, 1, {1: list(range(300, 315)), 2: list(range(315, 330))})

        result = league.build()

        window = result.draft.windows[0]
        assert window.problem is not None
        assert "0 of its 30 checkable picks are in the squads recorded" in window.problem
        assert window.picks == [] and window.undrafted_xi == []
        assert _hold(result).difference is None

    def test_a_few_picks_moved_on_before_the_gameweek_do_not_trip_it(self):
        league = _League()
        league.codes |= set(range(300, 330))
        picks = {1: [*range(300, 303), *range(103, 115)], 2: list(range(200, 215))}
        _save_draft(1, 1, picks)

        result = league.build()

        # 27 of the 30 picks are in the squads recorded in GW1.
        assert result.draft.windows[0].problem is None


class TestWhatGoesIntoTheHold:
    def test_a_held_squad_short_of_fifteen_is_skipped_not_scored_short(self):
        league = _League(gameweeks=3)
        _save_draft(1, 1, league.squads)
        # Alice's code-bearing squad is a player short in GW2 only; he scores 10 a week,
        # so dropping him from the held side would read as a loss of 10 for a manager
        # who never moved.
        league.table.update({(gw, 101): 10 for gw in (1, 2, 3)})

        result = league.build(uncoded=frozenset({(2, 1, 101)}))

        hold = _hold(result)
        assert hold.gameweeks == [1, 3] and hold.skipped == [2]
        assert hold.difference == 0
        # Bob's squad is whole in every week.
        assert _hold(result, 2).gameweeks == [1, 2, 3]

    def test_the_unplaced_threshold_is_a_full_squad_not_the_fullest_manager(self):
        league = _League(gameweeks=3)
        _save_draft(1, 1, league.squads)
        path = draft_snapshot_path(SEASON, LEAGUE, 1)
        body = json.loads(path.read_text())
        seen: set[int] = set()
        for row in body["choices"]:
            if row["entry"] not in seen:
                seen.add(row["entry"])
                row["element"] = 1  # one unknown player each: fourteen left to both
        path.write_text(json.dumps(body))

        result = league.build()

        assert result.draft.windows[0].unplaced_picks == 2
        assert _hold(result, 1).difference is None
        assert _hold(result, 2).difference is None

    def test_unplaceable_managers_picks_are_still_drafted_players(self):
        league = _League(gameweeks=3)
        _save_draft(1, 1, league.squads)
        league.table.update({(gw, c): 20 for gw in (1, 2, 3) for c in range(200, 215)})

        # Bob's rows carry no entry id, so his fifteen picks can't be placed on him.
        result = league.build(unmapped=frozenset({2}))

        window = result.draft.windows[0]
        assert window.unplaced_picks == 15
        # Nobody drafted by Bob is "undrafted" just because he can't be placed.
        assert not {p.code for p in window.undrafted_xi} & set(range(200, 215))
        assert window.undrafted_points < 100


class TestHeldPoints:
    def test_held_points_are_unknown_when_the_drafter_has_no_recorded_squad(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        # Alice never moved, but GW2 is a coarse row with no squad for her.
        result = league.build(coarse=frozenset({(2, 1)}))

        window = result.draft.windows[0]
        alice = [p for p in window.picks if p.manager_key == 1]
        bob = [p for p in window.picks if p.manager_key == 2]
        assert all(p.held_points is None and p.held_gameweeks == [1, 3, 4] for p in alice)
        assert all(p.held_points == 4 for p in bob)
        # A round holds one pick of each, so none of them has a total.
        assert all(r.held_points is None for r in window.rounds)
        assert serialize_draft_window(window)["picks"][0]["held_points"] is None

    def test_a_short_squad_leaves_only_the_pick_it_may_hide_unknown(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        # GW2: one of Alice's players has no code, so her recorded squad is fourteen.
        result = league.build(uncoded=frozenset({(2, 1, 105)}))

        window = result.draft.windows[0]
        alice = {p.code: p for p in window.picks if p.manager_key == 1}
        # 105 is the one the ledger could not match: whether he was held in GW2 is unknown.
        assert alice[105].held_points is None
        assert alice[105].held_gameweeks == [1, 3, 4]
        # Anyone else is named by that squad, so he was held and his points stand.
        assert alice[100].held_gameweeks == [1, 2, 3, 4] and alice[100].held_points == 4
        # Hold already skips the week; the round holding 105 has no held total.
        assert next(r for r in window.rounds if r.round == 6).held_points is None
        assert next(r for r in window.rounds if r.round == 1).held_points == 8
        assert _hold(result).skipped == [2]

    def test_round_held_points_add_up_the_picks(self):
        league = _League()
        _save_draft(1, 1, league.squads)
        league.moves[3, 1] = (900, 105)

        window = league.build().draft.windows[0]

        round6 = next(r for r in window.rounds if r.round == 6)
        # Alice's sixth pick (105) was dropped after GW2: 2 held of 4 scored. Bob's: 4 of 4.
        assert round6.points == 8 and round6.held_points == 6

    def test_a_pick_signed_again_counts_both_stints(self):
        league = _League(gameweeks=6)
        _save_draft(1, 1, league.squads)
        swapped = [900 if c == 105 else c for c in league.squads[1]]

        result = league.build(squad_overrides={(3, 1): swapped, (4, 1): swapped})

        pick = next(p for p in result.draft.windows[0].picks if p.code == 105)
        assert pick.held_gameweeks == [1, 2, 5, 6]
        assert pick.held_points == 4


class TestRedraftsAndRecords:
    def test_two_drafts_from_the_same_gameweek_measure_the_later_one_once(self):
        league = _League()
        _save_draft(1, 1, league.squads)
        _save_draft(2, 1, league.squads)

        result = league.build()

        measured, superseded = result.draft.windows
        assert measured.draft_id == 2 and measured.problem is None
        assert superseded.draft_id == 1
        assert superseded.problem is not None and "draft 2 came into force" in superseded.problem
        hold = _hold(result)
        assert hold.gameweeks == [1, 2, 3, 4]
        assert hold.drafted_points == hold.held_points == 11 * 4

    def test_a_draft_with_no_gameweek_warns_the_one_before_it_runs_on(self):
        league = _League(gameweeks=6)
        _save_draft(1, 1, league.squads)
        _save_draft(2, 4, league.squads)
        path = draft_snapshot_path(SEASON, LEAGUE, 2)
        body = json.loads(path.read_text())
        body.pop("league_draft")
        path.write_text(json.dumps(body))

        result = league.build()

        assert result.draft.without_gameweek == 1
        assert any("can't end the one before it" in q for q in result.qualifiers)
        assert [w.last_gameweek for w in result.draft.windows if w.problem is None] == [6]


class TestDraftsFplListsButNobodySaved:
    @staticmethod
    def _redraft_league() -> _League:
        league = _League()
        _save_draft(1, 1, league.squads)
        new = {1: [*range(100, 105), *range(905, 915)], 2: list(range(200, 215))}
        league.redraft = (3, new)
        return league

    def test_without_the_listing_an_unrecorded_redraft_leaves_the_window_running_on(self):
        # What the listing guards against: no snapshot of the GW3 redraft, so nothing ends
        # draft 1, which then judges the redrafted squads against the old fifteen.
        result = self._redraft_league().build()

        assert [(w.draft_id, w.last_gameweek) for w in result.draft.windows] == [(1, 4)]

    def test_a_listed_draft_with_no_snapshot_is_named_and_ends_the_one_before(self):
        result = self._redraft_league().build(listed=[ListedDraft(1, 1), ListedDraft(2, 3)])

        first, second = result.draft.windows
        assert (first.draft_id, first.first_gameweek, first.last_gameweek) == (1, 1, 2)
        assert first.problem is None
        assert _hold(result).gameweeks == [1, 2]
        assert (second.draft_id, second.first_gameweek, second.last_gameweek) == (2, 3, 4)
        assert second.problem is not None
        assert "FPL lists it but no snapshot of its picks was saved" in second.problem
        assert any("GW3-GW4) isn't measured: FPL lists it" in q for q in result.qualifiers)

    def test_a_listed_draft_that_was_saved_changes_nothing(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        result = league.build(listed=[ListedDraft(1, 1)])

        assert [(w.draft_id, w.problem) for w in result.draft.windows] == [(1, None)]
        assert _hold(result).gameweeks == [1, 2, 3, 4]

    def test_a_listed_draft_with_no_gameweek_is_named_and_counted(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        result = league.build(listed=[ListedDraft(1, 1), ListedDraft(2, None)])

        unplaced = next(w for w in result.draft.windows if w.draft_id == 2)
        assert unplaced.problem == "FPL lists it with no gameweek and no snapshot of its picks was saved"
        assert result.draft.without_gameweek == 1

    def test_listed_drafts_do_not_make_a_league_with_no_snapshot_recorded(self):
        result = _League().build(listed=[ListedDraft(1, 1)])

        # Still "no draft is recorded": nothing has been saved, whatever FPL lists.
        assert result.draft.drafts_recorded is False
        assert any("No draft is recorded" in q for q in result.qualifiers)
        assert result.draft.windows[0].problem is not None

    def test_an_unreadable_listing_is_said_when_a_draft_is_measured(self):
        league = _League()
        _save_draft(1, 1, league.squads)

        said = league.build(listed_unavailable=True)
        quiet = league.build()

        assert said.draft.listing_unavailable is True
        assert any("list of this league's drafts could not be read" in q for q in said.qualifiers)
        assert quiet.draft.listing_unavailable is False
        assert not any("list of this league's drafts" in q for q in quiet.qualifiers)

    def test_an_unreadable_listing_is_not_said_when_nothing_is_measured(self):
        result = _League().build(listed_unavailable=True)

        assert not any("list of this league's drafts" in q for q in result.qualifiers)
