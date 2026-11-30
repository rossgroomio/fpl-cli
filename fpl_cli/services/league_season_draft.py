"""Measures against the draft for draft leagues (issue #566, slice 4).

Three questions about each recorded draft, over the gameweeks it was in force:

- **Draft-and-hold**: the best valid eleven each gameweek from the fifteen a
  manager drafted, against the best valid eleven from the squad they actually
  held. Both sides are hindsight, picked the same way, so the difference is
  what the manager's moves since the draft did for them: positive means the
  squad they built beat the one they drafted.
- **Points by draft round**: what each round's picks scored while the draft
  was in force, whoever held them, and what each pick scored for the manager
  who drafted him.
- **The best undrafted eleven**: the best valid eleven, on points over the
  draft's window, from every player nobody drafted.

A redraft resets the baseline: each draft is measured over its own window,
from the gameweek its squads first played to the gameweek before the next
draft's. A draft whose picks were never saved, or don't say which gameweek
they came into force, is named and left out rather than guessed at.

Points are the swap measures' (`league_season_swaps`): FPL-Core-Insights'
per-gameweek files, used only for gameweeks whose figures agree with what the
ledger recorded. A drafted or held player with no row in a measured gameweek's
file was not in FPL's player list that week, so he scored nothing; such
player-gameweeks are counted and named.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fpl_cli.services.league_history_drafts import api_id
from fpl_cli.services.scoring.constants import VALID_FORMATIONS

if TYPE_CHECKING:
    from fpl_cli.services.league_history_drafts import RecordedDraft
    from fpl_cli.services.league_season_swaps import SwapLedger

_POSITIONS = ("GK", "DEF", "MID", "FWD")


@dataclass(frozen=True)
class DraftElement:
    """A draft-game element id as the main game knows him, for the season."""

    code: int
    name: str
    team: str
    position: str


@dataclass(frozen=True)
class DraftPickPoints:
    draft_id: int
    round: int
    pick: int
    manager_key: int
    manager_name: str
    code: int
    name: str
    team: str
    position: str
    # Over the draft's measured gameweeks, whoever held him.
    points: int
    # Only the measured gameweeks the drafting manager held him.
    held_gameweeks: list[int]
    held_points: int


@dataclass(frozen=True)
class RoundPoints:
    round: int
    picks: int
    points: int
    # The round's top scorer over the window: the first pick on a tie.
    best: DraftPickPoints | None


@dataclass(frozen=True)
class ElevenPlayer:
    code: int
    name: str
    team: str
    position: str
    points: int


@dataclass(frozen=True)
class DraftWindow:
    """One recorded draft and what it measured.

    `gameweeks` are the window's measured gameweeks; `skipped` the ones whose
    points could not be used. `problem` is set, and nothing measured, when
    the draft's picks can't be read: lost before any was saved, a snapshot
    with no gameweek, or picks naming players this season's list doesn't hold.
    """

    draft_id: int
    first_gameweek: int | None
    last_gameweek: int | None
    gameweeks: list[int] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)
    problem: str | None = None
    rounds: list[RoundPoints] = field(default_factory=list)
    picks: list[DraftPickPoints] = field(default_factory=list)
    undrafted_xi: list[ElevenPlayer] = field(default_factory=list)
    undrafted_points: int | None = None
    # Pick rows that name an element or entry this can't place.
    unplaced_picks: int = 0


@dataclass(frozen=True)
class DraftHold:
    """One manager's draft-and-hold, summed over every measured window.

    `difference` is held minus drafted. None throughout when no gameweek was
    measured for the manager, which is not the same as measuring a draw.
    """

    gameweeks: list[int]
    skipped: list[int]
    drafted_points: int | None
    held_points: int | None
    difference: int | None


@dataclass(frozen=True)
class DraftMeasures:
    windows: list[DraftWindow]
    by_manager: dict[int, DraftHold]
    # Player-gameweeks a drafted or held player had no points row in a
    # measured gameweek's file, and scored nothing.
    missing_rows: int = 0
    # Whether any draft was recorded at all; when none was, nothing here can
    # be measured and the command says why.
    drafts_recorded: bool = True


def best_eleven(players: Iterable[tuple[str, int]]) -> tuple[int, list[int]] | None:
    """The best valid eleven from `(position, points)` pairs.

    Returns the total and the indexes of the eleven chosen, or None when no
    valid formation can be fielded. Ties within a position go to the earlier
    entry, so the same input always picks the same eleven.
    """
    by_position: dict[str, list[tuple[int, int]]] = {p: [] for p in _POSITIONS}
    for index, (position, points) in enumerate(players):
        if position in by_position:
            by_position[position].append((points, index))
    for ranked in by_position.values():
        ranked.sort(key=lambda pair: (-pair[0], pair[1]))
    best: tuple[int, list[int]] | None = None
    for def_n, mid_n, fwd_n in VALID_FORMATIONS:
        counts = {"GK": 1, "DEF": def_n, "MID": mid_n, "FWD": fwd_n}
        if any(len(by_position[p]) < n for p, n in counts.items()):
            continue
        chosen = [pair for p, n in counts.items() for pair in by_position[p][:n]]
        total = sum(points for points, _ in chosen)
        if best is None or total > best[0]:
            best = (total, sorted(index for _, index in chosen))
    return best


def _windows(drafts: Sequence[RecordedDraft], start: int, through: int) -> list[tuple[RecordedDraft, int, int]]:
    """Each placed draft with the span it was in force, inside the season's span."""
    placed = [d for d in drafts if d.gameweek is not None]
    spans: list[tuple[RecordedDraft, int, int]] = []
    for i, draft in enumerate(placed):
        first = max(draft.gameweek or start, start)
        later = [d.gameweek for d in placed[i + 1:] if d.gameweek is not None and d.gameweek > (draft.gameweek or 0)]
        last = min(through, min(later) - 1) if later else through
        if first <= last:
            spans.append((draft, first, last))
    return spans


def build_draft_measures(
    ledger: SwapLedger,
    points: Mapping[int, Mapping[int, int]] | None,
    usable: Iterable[int],
    drafts: Sequence[RecordedDraft],
    elements: Mapping[int, DraftElement] | None,
    *,
    start_gameweek: int,
    through_gameweek: int,
    names: Mapping[int, str],
) -> DraftMeasures:
    """Measure every recorded draft over the gameweeks it was in force.

    `usable` are the gameweeks whose points the swap measures accepted.
    `elements` maps the draft game's element ids, which the picks name, to
    the main game's players; None when the draft game's player list could not
    be read, which leaves every draft unmeasured and says so.
    """
    usable_set = set(usable)
    pts: Mapping[int, Mapping[int, int]] = points or {}
    scored: dict[tuple[int, int], int] = {}
    missing: set[tuple[int, int]] = set()

    def score(gw: int, code: int) -> int:
        if (gw, code) in scored:
            return scored[gw, code]
        value = pts.get(gw, {}).get(code)
        if value is None:
            value = ledger.ledger_points.get(gw, {}).get(code)
        if value is None:
            missing.add((gw, code))
            value = 0
        scored[gw, code] = value
        return value

    windows: list[DraftWindow] = []
    hold_gameweeks: dict[int, list[int]] = {}
    hold_skipped: dict[int, list[int]] = {}
    drafted_totals: dict[int, int] = {}
    held_totals: dict[int, int] = {}

    for draft in drafts:
        if draft.gameweek is None:
            windows.append(DraftWindow(
                draft.draft_id, None, None,
                problem="its saved record doesn't say which gameweek it came into force",
            ))
    for draft, first, last in _windows(drafts, start_gameweek, through_gameweek):
        span = list(range(first, last + 1))
        measured = [gw for gw in span if gw in usable_set] if points is not None else []
        skipped = [gw for gw in span if gw not in measured]
        if draft.lost or not draft.choices:
            windows.append(DraftWindow(
                draft.draft_id, first, last, skipped=span,
                problem=(
                    "its picks were gone before any were saved" if draft.lost
                    else "no saved copy of its picks can be read"
                ),
            ))
            continue
        if elements is None:
            windows.append(DraftWindow(
                draft.draft_id, first, last, skipped=span,
                problem="the draft game's player list could not be read",
            ))
            continue

        picks: list[DraftPickPoints] = []
        unplaced = 0
        drafted: dict[int, list[DraftElement]] = {}
        for row in sorted(draft.choices, key=lambda r: (api_id(r.get("index")) or 0)):
            element = elements.get(api_id(row.get("element")) or -1)
            entry = api_id(row.get("entry"))
            key = ledger.entries.get(entry) if entry is not None else None
            round_no, pick_no = api_id(row.get("round")), api_id(row.get("pick"))
            if element is None or key is None or round_no is None or pick_no is None:
                unplaced += 1
                continue
            drafted.setdefault(key, []).append(element)
            squads = ledger.squads.get(key, {})
            held = [gw for gw in measured if element.code in squads.get(gw, frozenset())]
            picks.append(DraftPickPoints(
                draft_id=draft.draft_id, round=round_no, pick=pick_no,
                manager_key=key, manager_name=names.get(key, ""),
                code=element.code, name=element.name, team=element.team,
                position=element.position,
                points=sum(score(gw, element.code) for gw in measured),
                held_gameweeks=held,
                held_points=sum(score(gw, element.code) for gw in held),
            ))

        rounds: list[RoundPoints] = []
        for round_no in sorted({p.round for p in picks}):
            in_round = [p for p in picks if p.round == round_no]
            rounds.append(RoundPoints(
                round=round_no, picks=len(in_round), points=sum(p.points for p in in_round),
                best=max(in_round, key=lambda p: (p.points, -p.pick)),
            ))

        # Draft-and-hold, each gameweek, for every manager whose fifteen were all placed.
        # A manager with a pick that couldn't be placed has no full fifteen to
        # field, so their draft-and-hold is left out for this window.
        full = max((len(f) for f in drafted.values()), default=0)
        for key, fifteen in drafted.items():
            squads = ledger.squads.get(key, {})
            for gw in span:
                if len(fifteen) < full:
                    hold_skipped.setdefault(key, []).append(gw)
                    continue
                held_codes = squads.get(gw)
                if gw not in measured or held_codes is None:
                    hold_skipped.setdefault(key, []).append(gw)
                    continue
                drafted_xi = best_eleven((e.position, score(gw, e.code)) for e in fifteen)
                held_list = sorted(held_codes)
                held_xi = best_eleven(
                    (ledger.positions.get(code, ""), score(gw, code)) for code in held_list
                )
                if drafted_xi is None or held_xi is None:
                    hold_skipped.setdefault(key, []).append(gw)
                    continue
                hold_gameweeks.setdefault(key, []).append(gw)
                drafted_totals[key] = drafted_totals.get(key, 0) + drafted_xi[0]
                held_totals[key] = held_totals.get(key, 0) + held_xi[0]

        # The best undrafted eleven over the window, on points summed across it.
        drafted_codes = {p.code for p in picks}
        pool: list[DraftElement] = [
            e for e in {e.code: e for e in elements.values()}.values()
            if e.code not in drafted_codes
        ]
        pool.sort(key=lambda e: e.code)
        totals = [sum(pts.get(gw, {}).get(e.code, 0) for gw in measured) for e in pool]
        undrafted = best_eleven((e.position, t) for e, t in zip(pool, totals, strict=True)) if measured else None
        xi = [] if undrafted is None else [
            ElevenPlayer(pool[i].code, pool[i].name, pool[i].team, pool[i].position, totals[i])
            for i in undrafted[1]
        ]
        xi.sort(key=lambda p: (_POSITIONS.index(p.position), -p.points, p.code))

        windows.append(DraftWindow(
            draft_id=draft.draft_id, first_gameweek=first, last_gameweek=last,
            gameweeks=measured, skipped=skipped, rounds=rounds, picks=picks,
            undrafted_xi=xi, undrafted_points=None if undrafted is None else undrafted[0],
            unplaced_picks=unplaced,
        ))

    by_manager: dict[int, DraftHold] = {}
    for key in names:
        gws = hold_gameweeks.get(key, [])
        measured_any = bool(gws)
        by_manager[key] = DraftHold(
            gameweeks=gws,
            skipped=sorted(set(hold_skipped.get(key, []))),
            drafted_points=drafted_totals.get(key) if measured_any else None,
            held_points=held_totals.get(key) if measured_any else None,
            difference=(held_totals[key] - drafted_totals[key]) if measured_any else None,
        )

    windows.sort(key=lambda w: (w.first_gameweek is None, w.first_gameweek or 0, w.draft_id))
    return DraftMeasures(
        windows=windows, by_manager=by_manager, missing_rows=len(missing),
        drafts_recorded=bool(drafts),
    )


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------


def _pick(p: DraftPickPoints) -> dict[str, object]:
    return {
        "round": p.round,
        "pick": p.pick,
        "manager_key": p.manager_key,
        "manager_name": p.manager_name,
        "player": {"code": p.code, "name": p.name, "team": p.team, "position": p.position},
        "points": p.points,
        "held_gameweeks": p.held_gameweeks,
        "held_points": p.held_points,
    }


def serialize_draft_window(w: DraftWindow) -> dict[str, object]:
    return {
        "draft_id": w.draft_id,
        "first_gameweek": w.first_gameweek,
        "last_gameweek": w.last_gameweek,
        "gameweeks": w.gameweeks,
        "skipped_gameweeks": w.skipped,
        "problem": w.problem,
        "rounds": [
            {
                "round": r.round, "picks": r.picks, "points": r.points,
                "best": _pick(r.best) if r.best else None,
            }
            for r in w.rounds
        ],
        "picks": [_pick(p) for p in w.picks],
        "undrafted_xi": [
            {"code": p.code, "name": p.name, "team": p.team, "position": p.position,
             "points": p.points}
            for p in w.undrafted_xi
        ],
        "undrafted_points": w.undrafted_points,
        "unplaced_picks": w.unplaced_picks,
    }


def serialize_draft_hold(h: DraftHold) -> dict[str, object]:
    return {
        "gameweeks": h.gameweeks,
        "skipped_gameweeks": h.skipped,
        "drafted_points": h.drafted_points,
        "held_points": h.held_points,
        "difference": h.difference,
    }
