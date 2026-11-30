"""Measures against the draft for draft leagues (issue #566, slice 4).

Three questions about each recorded draft, over the gameweeks it was in force:

- **Draft-and-hold**: the best valid eleven each gameweek from the fifteen a
  manager drafted, against the best valid eleven from the squad they actually
  held. Both sides are hindsight, picked the same way, so the difference is
  what the manager's moves since the draft did for them: positive means the
  squad they built beat the one they drafted.
- **Points by draft round**: what each round's picks scored in total while
  the draft was in force, whether anyone held them or not, and what each pick
  scored for the manager who drafted him.
- **The best undrafted eleven**: the best valid eleven, on points over the
  draft's window, from every player nobody drafted.

A redraft resets the baseline: each draft is measured over its own window,
from the gameweek its squads first played to the gameweek before the next
draft's. A draft whose picks were never saved, or don't say which gameweek
they came into force, is named and left out rather than guessed at.

Points are the swap measures' (`league_season_swaps`): FPL-Core-Insights'
per-gameweek files, used only for gameweeks whose figures agree with what the
ledger recorded. A draft with no such gameweek in its window is named and left
out, never printed as a window of zeros. A drafted or held player with no row
in a measured gameweek's file was not in FPL's player list that week, so he
scored nothing; such player-gameweeks are counted and named.

Two drafts that came into force in the same gameweek are one draft's redo of the
other: only the later one is measured. And because the saved picks name the
draft game's own element ids, read through its player list as it is now, a
draft whose picks mostly disagree with the squads recorded when it came into
force is named and left out rather than measured against the wrong players.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fpl_cli.services.league_history_drafts import RecordedDraft, api_id
from fpl_cli.services.scoring.constants import VALID_FORMATIONS

if TYPE_CHECKING:
    from fpl_cli.services.league_season_swaps import SwapLedger

_POSITIONS = ("GK", "DEF", "MID", "FWD")

# A draft squad: two keepers, five defenders, five midfielders, three forwards.
SQUAD_SIZE = 15

# The share of a draft's checkable picks that must be in the drafter's recorded
# squad when the draft came into force, or the picks are not read as the
# players they name (a player list from another season, a join on the wrong id).
_MIN_PICK_AGREEMENT = 0.5


@dataclass(frozen=True)
class ListedDraft:
    """A draft FPL's league details say has been held, and when it came into force.

    The league details list every held draft whether or not a snapshot of its
    picks was ever saved, so a redraft nobody recorded still ends the draft
    before it. `gameweek` is None when the entry doesn't say.
    """

    draft_id: int
    gameweek: int | None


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
    # Over the draft's measured gameweeks in total, owned or not.
    points: int
    # The measured gameweeks the drafting manager held him, a stint after
    # letting him go and signing him again included.
    held_gameweeks: list[int]
    # What he scored in those. None when the drafter has no recorded squad in
    # a measured gameweek: whether he held him then is unknown, not "no".
    held_points: int | None


@dataclass(frozen=True)
class RoundPoints:
    round: int
    picks: int
    # Whoever held the picks, then only while their drafters did (None when
    # any pick's is unknown).
    points: int
    held_points: int | None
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
    # Recorded drafts that don't say which gameweek they came into force: they
    # can't end the draft before them, which then runs on across them.
    without_gameweek: int = 0
    # FPL's list of the league's drafts could not be read, so a redraft nobody
    # saved can't be told from none.
    listing_unavailable: bool = False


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


def _pick_mismatch(
    picks: Sequence[DraftPickPoints], ledger: SwapLedger, draft_gameweek: int | None, first: int,
) -> str | None:
    """Why a draft's picks can't be trusted to name the players they seem to, else None.

    The picks name the draft game's element ids, read through its player list
    as it is now. Where the ledger recorded the draft's own first gameweek, a
    pick is a player the drafter went on to hold, give or take the odd move
    made before it: when most picks are in no recorded squad, the ids are being
    read against the wrong list (a new season's) or joined to the wrong
    manager. Not checkable, and so not refused, when the ledger starts later
    than the draft: its squads have had waivers to move on by then.
    """
    if draft_gameweek is None or first != draft_gameweek:
        return None
    checkable = in_squad = 0
    for pick in picks:
        squad = ledger.squads.get(pick.manager_key, {}).get(first)
        if squad is None:
            continue
        checkable += 1
        in_squad += pick.code in squad
    if checkable < SQUAD_SIZE or in_squad >= checkable * _MIN_PICK_AGREEMENT:
        return None
    return (
        f"only {in_squad} of its {checkable} checkable picks are in the squads recorded when it "
        f"came into force, so they can't be matched to the right players"
    )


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
    listed: Sequence[ListedDraft] | None = None,
    listing_unavailable: bool = False,
) -> DraftMeasures:
    """Measure every recorded draft over the gameweeks it was in force.

    `usable` are the gameweeks whose points the swap measures accepted.
    `elements` maps the draft game's element ids, which the picks name, to
    the main game's players; None when the draft game's player list could not
    be read, which leaves every draft unmeasured and says so. `listed` are the
    drafts the league details say were held (None when they could not be
    read): one with no saved snapshot is named, and still ends the draft before
    it, so a redraft nobody recorded doesn't leave the earlier window running
    on across it. `listing_unavailable` says that list could not be read, which
    the measures then say rather than read as no unsaved redraft.
    """
    recorded = list(drafts)
    saved_ids = {d.draft_id for d in recorded}
    unsaved = {ld.draft_id for ld in listed or () if ld.draft_id not in saved_ids}
    drafts = sorted(
        [*recorded, *(
            RecordedDraft(ld.draft_id, ld.gameweek, []) for ld in listed or ()
            if ld.draft_id in unsaved
        )],
        key=lambda d: (d.gameweek is None, d.gameweek or 0, d.draft_id),
    )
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
                problem=(
                    "FPL lists it with no gameweek and no snapshot of its picks was saved"
                    if draft.draft_id in unsaved
                    else "its saved record doesn't say which gameweek it came into force"
                ),
            ))
    # Two drafts in force from the same gameweek: the later one is the redo.
    # Measured side by side both would run to the same end and double every
    # manager's gameweeks and totals.
    redo = {
        gw: max(d.draft_id for d in drafts if d.gameweek == gw)
        for gw in {d.gameweek for d in drafts if d.gameweek is not None}
    }
    current: list[RecordedDraft] = []
    for draft in drafts:
        if draft.gameweek is not None and draft.draft_id != redo[draft.gameweek]:
            windows.append(DraftWindow(
                draft.draft_id, None, None,
                problem=(
                    f"draft {redo[draft.gameweek]} came into force in the same gameweek "
                    f"(GW{draft.gameweek}) and replaces it"
                ),
            ))
        else:
            current.append(draft)
    for draft, first, last in _windows(current, start_gameweek, through_gameweek):
        span = list(range(first, last + 1))
        measured = [gw for gw in span if gw in usable_set] if points is not None else []
        skipped = [gw for gw in span if gw not in measured]
        if draft.lost or not draft.choices:
            if draft.lost:
                why = "its picks were gone before any were saved"
            elif draft.draft_id in unsaved:
                why = (
                    "FPL lists it but no snapshot of its picks was saved ('fpl league-recap "
                    "--draft' saves a draft's picks while FPL still serves them)"
                )
            else:
                why = "no saved copy of its picks can be read"
            windows.append(DraftWindow(
                draft.draft_id, first, last, skipped=span, problem=why,
            ))
            continue
        if elements is None:
            windows.append(DraftWindow(
                draft.draft_id, first, last, skipped=span,
                problem="the draft game's player list could not be read",
            ))
            continue
        if not measured:
            # Nothing to add up. Building the picks anyway would print every
            # round as a measured zero, which is the one thing this never does.
            windows.append(DraftWindow(
                draft.draft_id, first, last, skipped=span,
                problem=(
                    "the player points could not be fetched" if points is None
                    else "none of its gameweeks has points that can be used"
                ),
            ))
            continue

        picks: list[DraftPickPoints] = []
        unplaced = 0
        drafted: dict[int, list[DraftElement]] = {}
        # Every player a pick names, whether or not his manager could be
        # placed: one nobody could place was still drafted, so he is not
        # undrafted.
        drafted_codes: set[int] = set()
        for row in sorted(draft.choices, key=lambda r: (api_id(r.get("index")) or 0)):
            element = elements.get(api_id(row.get("element")) or -1)
            if element is not None:
                drafted_codes.add(element.code)
            entry = api_id(row.get("entry"))
            key = ledger.entries.get(entry) if entry is not None else None
            round_no, pick_no = api_id(row.get("round")), api_id(row.get("pick"))
            if element is None or key is None or round_no is None or pick_no is None:
                unplaced += 1
                continue
            drafted.setdefault(key, []).append(element)
            squads = ledger.squads.get(key, {})
            held = [gw for gw in measured if element.code in squads.get(gw, frozenset())]
            # A measured gameweek with no recorded squad for the drafter, or one
            # short of fifteen identified players that doesn't name him (an
            # unmatched player could be him), is unknown, not a gameweek he
            # didn't hold the player.
            held_known = all(
                gw in squads and (
                    element.code in squads[gw] or len(squads[gw]) >= SQUAD_SIZE
                )
                for gw in measured
            )
            picks.append(DraftPickPoints(
                draft_id=draft.draft_id, round=round_no, pick=pick_no,
                manager_key=key, manager_name=names.get(key, ""),
                code=element.code, name=element.name, team=element.team,
                position=element.position,
                points=sum(score(gw, element.code) for gw in measured),
                held_gameweeks=held,
                held_points=sum(score(gw, element.code) for gw in held) if held_known else None,
            ))

        if not picks:
            windows.append(DraftWindow(
                draft.draft_id, first, last, skipped=span, unplaced_picks=unplaced,
                problem="none of its picks could be placed on a manager and a player",
            ))
            continue
        mismatch = _pick_mismatch(picks, ledger, draft.gameweek, first)
        if mismatch is not None:
            windows.append(DraftWindow(
                draft.draft_id, first, last, skipped=span, unplaced_picks=unplaced,
                problem=mismatch,
            ))
            continue

        rounds: list[RoundPoints] = []
        for round_no in sorted({p.round for p in picks}):
            in_round = [p for p in picks if p.round == round_no]
            held_pts = [p.held_points for p in in_round]
            rounds.append(RoundPoints(
                round=round_no, picks=len(in_round), points=sum(p.points for p in in_round),
                held_points=None if any(h is None for h in held_pts) else sum(
                    h for h in held_pts if h is not None
                ),
                best=max(in_round, key=lambda p: (p.points, -p.pick)),
            ))

        # Draft-and-hold, each gameweek, for every manager whose fifteen were all placed.
        # A manager with a pick that couldn't be placed has no full fifteen to
        # field, so their draft-and-hold is left out for this window. The same
        # goes for a gameweek whose recorded squad is short of fifteen
        # identified players (one with no code, or no position, has no points
        # or place to be picked on): fifteen against fourteen is not a fair
        # fight, and a manager who never moved would read as having lost ground.
        for key, fifteen in drafted.items():
            squads = ledger.squads.get(key, {})
            for gw in span:
                if len(fifteen) != SQUAD_SIZE:
                    hold_skipped.setdefault(key, []).append(gw)
                    continue
                held_codes = squads.get(gw)
                if gw not in measured or held_codes is None:
                    hold_skipped.setdefault(key, []).append(gw)
                    continue
                held_players = [
                    (ledger.positions.get(code, ""), score(gw, code)) for code in sorted(held_codes)
                ]
                if sum(1 for position, _ in held_players if position in _POSITIONS) != SQUAD_SIZE:
                    hold_skipped.setdefault(key, []).append(gw)
                    continue
                drafted_xi = best_eleven((e.position, score(gw, e.code)) for e in fifteen)
                held_xi = best_eleven(held_players)
                if drafted_xi is None or held_xi is None:
                    hold_skipped.setdefault(key, []).append(gw)
                    continue
                hold_gameweeks.setdefault(key, []).append(gw)
                drafted_totals[key] = drafted_totals.get(key, 0) + drafted_xi[0]
                held_totals[key] = held_totals.get(key, 0) + held_xi[0]

        # The best undrafted eleven over the window, on points summed across it.
        pool: list[DraftElement] = [
            e for e in {e.code: e for e in elements.values()}.values()
            if e.code not in drafted_codes
        ]
        pool.sort(key=lambda e: e.code)
        totals = [sum(pts.get(gw, {}).get(e.code, 0) for gw in measured) for e in pool]
        undrafted = best_eleven((e.position, t) for e, t in zip(pool, totals, strict=True))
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
        drafts_recorded=bool(recorded),
        without_gameweek=sum(1 for d in drafts if d.gameweek is None),
        listing_unavailable=listing_unavailable,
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
                "held_points": r.held_points,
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
