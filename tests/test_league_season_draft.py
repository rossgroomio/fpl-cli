"""Tests for the measures against the draft (issue #566, slice 4)."""

from __future__ import annotations

import json

from fpl_cli.models.league_history import LedgerPlayer, LedgerTransaction
from fpl_cli.services.league_history import LeagueHistoryStore
from fpl_cli.services.league_history_drafts import draft_snapshot_path, lost_draft_path
from fpl_cli.services.league_season import build_league_season, serialize_manager_season
from fpl_cli.services.league_season_draft import (
    DraftElement,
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

    def build(self, *, elements: str | None = "all", points: str | None = "all"):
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
                rows.append(make_history_row(
                    fpl_format="draft", gameweek=gw, manager_key=key, manager_name=f"M{key}",
                    entry_id=ENTRY[key], gross_points=40, transactions=txns, lost_claims=[],
                    squad=[
                        LedgerPlayer(name=f"P{c}", team="ARS", position=_position(c), code=c,
                                     points=self.pts(gw, c), contributed=slot < 11)
                        for slot, c in enumerate(squads[key])
                    ],
                ))
            self.store.append_rows(gw, rows)
        swap_points = (
            {gw: {c: self.pts(gw, c) for c in self.codes} for gw in self.gameweeks}
            if points == "all" else None
        )
        return build_league_season(
            self.store, self.gameweeks[-1], swap_points=swap_points,
            draft_elements=_elements(self.codes) if elements == "all" else None,
            draft_elements_unavailable=elements is None,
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
        assert result.draft.windows[0].undrafted_points is None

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
