"""Swap value and squad-place regret for draft leagues (issue #566, slices 2 and 3).

Two questions about every completed waiver or free-agent move:

- **Swap value**: what the player brought in scored while he stayed in the
  squad, minus what the player dropped scored over the same gameweeks. Bench
  points count -- the measure is about the squad place, not the line-up -- and
  a pickup dropped again before he played scores nothing.
- **Squad-place regret**: what the dropped player has scored since, against
  everything that squad place has produced since, following the place through
  later moves. Positive means the manager would have done better keeping him.

A move is the one a gameweek's chain amounts to, never a step inside one: B in
for A then C in for B is C in for A, and a closed loop is no move. The chains
are `draft_transaction_chains()`'s, the same helper the recap's waiver awards
and editorial use (#501, #522), so the season and the week never disagree about
which moves form one.

Points come from FPL-Core-Insights' per-gameweek files, which carry every
player whether or not anyone held him. The ledger records the points of every
squad player too, so each gameweek is checked against it before use: one whose
file disagrees with what the league recorded is left out, on both sides of
every move at once, and named. A gameweek with no published points is left out
and named the same way. Nothing is scored as zero for want of a figure.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from fpl_cli.models.league_history import CaptureStatus, LeagueHistoryRow

if TYPE_CHECKING:
    from fpl_cli.cli._league_recap_types import RecapDraftTransaction, RecapManagerPlayer
    from fpl_cli.services.league_season_classic_moves import ClassicTransferRead

POINTS_SOURCE = "FPL-Core-Insights per-gameweek player stats"


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SwapPlayer:
    code: int
    name: str
    team: str


@dataclass(frozen=True)
class PlaceRegret:
    """What the dropped player scored since, against what his squad place scored.

    `gameweeks` runs from the move to the last gameweek the place could be
    followed, less any gameweek without usable points. `followed` lists the
    codes that held the place, in order. `place_lost_at` is the gameweek the
    place could no longer be followed -- its holder left the squad with no
    recorded move replacing him, a trade or a gap in the record -- and None
    when it was followed to the end of the window. `value` is None when a
    player in it has no points row in a gameweek that was otherwise usable.
    """

    gameweeks: list[int]
    released_points: int | None
    place_points: int | None
    value: int | None
    followed: list[int]
    place_lost_at: int | None


@dataclass(frozen=True)
class SwapMove:
    """One completed move, measured over the gameweeks the incoming player stayed.

    `gameweeks` are the ones counted: from the move to the last gameweek he
    was held, less any without usable points, which are in
    `skipped_gameweeks`. A gameweek with no recorded squad for the manager
    inside his stay counts -- nothing says he left -- but one at the end of
    it does not. `still_held` says he was in the squad through the last
    gameweek measured; a stay a redraft cut short is never still held.
    `value` is None when either player has no points row in a gameweek
    that was otherwise usable, and when no gameweek of the stay had usable
    points at all: nothing was measured, which is not a measured zero.
    `continues_place` is True when the player let go was himself brought in
    by an earlier move in the same squad place, whose regret already covers
    this one's stretch.
    """

    manager_key: int
    manager_name: str
    gameweek: int
    kind: str
    player_in: SwapPlayer
    player_out: SwapPlayer
    passed_through: list[str]
    gameweeks: list[int]
    skipped_gameweeks: list[int]
    still_held: bool
    in_points: int | None
    out_points: int | None
    value: int | None
    regret: PlaceRegret
    continues_place: bool = False
    # Classic only. Whether FPL's record settles which player replaced which
    # (always True for draft, whose feed pairs every move), how many moves
    # shared the position that gameweek, and the hit the manager took that
    # gameweek, carried by each of its moves and netted once per manager.
    firm: bool = True
    group_size: int = 1
    week_hit: int | None = None
    # Classic only: the move was made in a gameweek the manager played a
    # wildcard. It can still be firm, when it was confirmed apart from the
    # rest of the week's transfers in its position.
    wildcard: bool = False


@dataclass(frozen=True)
class ManagerSwaps:
    """One manager's moves, totalled over the measured ones.

    `gameweeks` are the gameweeks whose moves were read: every gameweek with a
    measured row for this manager. `hit_rate` is the share of measured moves
    whose value was positive; a level move counts against it. Best and worst
    are ranked on value, then the earlier gameweek, then the code, so a tie
    always lands the same way. `regret_total` adds one regret per squad
    place, the first move that let it go: a later move in the same place
    (A for X, then X for Y) is measured over a stretch the first move's regret
    already covers, so summing both would count the same points twice.
    `regret_measured` is the number of places in that total.
    """

    gameweeks: list[int]
    moves: int
    measured: int
    total: int | None
    wins: int
    losses: int
    level: int
    hit_rate: float | None
    best: SwapMove | None
    worst: SwapMove | None
    regret_measured: int
    regret_total: int | None
    worst_regret: SwapMove | None
    # Classic only: every hit recorded in the gameweeks read, and the total net
    # of them. None for draft, which has no hits, and `net_total` is None for a
    # manager with a gameweek set aside or a move in a gameweek whose hit was
    # not recorded: the gain does not cover the weeks the hits do. `set_aside`
    # are the gameweeks whose transfers were set aside, for any reason.
    hits: int | None = None
    net_total: int | None = None
    set_aside: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class SwapCoverage:
    """Which gameweeks' points the measures could use, and why the rest could not."""

    usable: list[int] = field(default_factory=list)
    unpublished: list[int] = field(default_factory=list)
    # Gameweeks with no recorded squad points, so a file for them has nothing
    # to be checked against and cannot be trusted.
    unverified: list[int] = field(default_factory=list)
    # gameweek -> how many recorded squad players' points disagreed.
    disagreeing: dict[int, int] = field(default_factory=dict)
    # The points could not be fetched at all.
    unreachable: bool = False
    uncoded_moves: int = 0
    closed_loops: int = 0
    # Classic: (manager_key, gameweek) whose collapsed transfers did not
    # account for the change of recorded squad, or whose squad changed with no
    # transfer listed at all, so their moves were set aside.
    unreconciled: list[tuple[int, int]] = field(default_factory=list)
    # Classic: (manager_key, gameweek) with transfers but no recorded squad on
    # one side to check them against (the gameweek, or the one before it, was
    # not captured in detail), so their moves were set aside unchecked.
    unchecked: list[tuple[int, int]] = field(default_factory=list)
    # Classic: managers whose transfer history could not be fetched.
    transfers_missing: list[int] = field(default_factory=list)
    # Classic: why no transfer history was read at all, or None.
    transfers_unavailable: str | None = None
    # Classic: transfer rows naming a player the season's list doesn't hold.
    unplaced_transfers: int = 0


@dataclass(frozen=True)
class LeagueSwaps:
    by_manager: dict[int, ManagerSwaps]
    moves: list[SwapMove]
    coverage: SwapCoverage
    # Gameweeks a redraft came into force inside the span: every window ends
    # the gameweek before the next one.
    redrafts: list[int] = field(default_factory=list)
    # Saved draft snapshots that don't say which gameweek they came into force.
    unplaced_drafts: int = 0
    # Draft: whether any draft was recorded at all. When none was, a redraft
    # is invisible and every window may run across one. True for classic.
    drafts_recorded: bool = True


# ---------------------------------------------------------------------------
# What the sweep hands over
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Move:
    manager_key: int
    gameweek: int
    kind: str
    player_in: SwapPlayer
    player_out: SwapPlayer
    passed_through: tuple[str, ...]
    firm: bool = True
    group_size: int = 1


@dataclass
class SwapLedger:
    """Everything the season sweep collects for the swap measures.

    Filled one resolved gameweek at a time by `record_gameweek`, then measured
    by `build_swaps`. Squads are the codes recorded each gameweek, per
    manager; `ledger_points` the points the ledger recorded for every
    matched squad player, which is what each gameweek's dataset file is
    checked against.
    """

    squads: dict[int, dict[int, frozenset[int]]] = field(default_factory=dict)
    ledger_points: dict[int, dict[int, int]] = field(default_factory=dict)
    moves: list[_Move] = field(default_factory=list)
    move_gameweeks: dict[int, list[int]] = field(default_factory=dict)
    uncoded_moves: int = 0
    closed_loops: int = 0
    # Classic only: each gameweek's hit, the Free Hit gameweeks (a one-week
    # squad, so neither a holding nor a move), and what the classic reader
    # set aside.
    hits: dict[int, dict[int, int]] = field(default_factory=dict)
    free_hits: dict[int, set[int]] = field(default_factory=dict)
    wildcards: dict[int, set[int]] = field(default_factory=dict)
    # Each squad player's position as last recorded, and each manager's FPL
    # entry id to their manager key: what the measures against the draft
    # read the held squads and the draft's picks with.
    positions: dict[int, str] = field(default_factory=dict)
    entries: dict[int, int] = field(default_factory=dict)
    unreconciled: list[tuple[int, int]] = field(default_factory=list)
    unchecked: list[tuple[int, int]] = field(default_factory=list)
    transfers_missing: list[int] = field(default_factory=list)
    transfers_unavailable: str | None = None
    unplaced_transfers: int = 0

    def record_gameweek(self, gameweek: int, resolved: Mapping[int, LeagueHistoryRow]) -> None:
        for key, row in sorted(resolved.items()):
            if row.capture_status is not CaptureStatus.OK:
                continue
            self.move_gameweeks.setdefault(key, []).append(gameweek)
            if row.entry_id is not None:
                self.entries[row.entry_id] = key
            if row.transfer_cost is not None:
                self.hits.setdefault(key, {})[gameweek] = row.transfer_cost
            if row.active_chip == "freehit":
                self.free_hits.setdefault(key, set()).add(gameweek)
            elif row.active_chip == "wildcard":
                self.wildcards.setdefault(key, set()).add(gameweek)
            if row.squad:
                if row.active_chip != "freehit":
                    self.squads.setdefault(key, {})[gameweek] = frozenset(
                        p.code for p in row.squad if p.code is not None
                    )
                recorded = self.ledger_points.setdefault(gameweek, {})
                for p in row.squad:
                    if p.code is not None and not p.unmatched:
                        recorded[p.code] = p.points
                        self.positions[p.code] = p.position
            self._record_moves(key, gameweek, row)

    def _record_moves(self, key: int, gameweek: int, row: LeagueHistoryRow) -> None:
        if not row.transactions:
            return
        from fpl_cli.cli._league_recap_types import draft_transaction_chains

        txns: list[RecapDraftTransaction] = []
        for t in row.transactions:
            move = cast("RecapDraftTransaction", {
                "player_in": t.player_in, "player_in_team": t.player_in_team,
                "player_in_points": t.player_in_points,
                "player_out": t.player_out, "player_out_team": t.player_out_team,
                "player_out_points": t.player_out_points,
                "net": t.net, "kind": t.kind,
            })
            if t.player_in_code is not None:
                move["player_in_code"] = t.player_in_code
            if t.player_out_code is not None:
                move["player_out_code"] = t.player_out_code
            txns.append(move)
        squad = [
            cast("RecapManagerPlayer", {"name": p.name, "code": p.code}) for p in row.squad
        ]
        chains = draft_transaction_chains(txns, squad)
        by_start = {id(chain.moves[0]): chain for chain in chains}
        in_chain = {id(m) for chain in chains for m in chain.moves}

        for t in txns:
            chain = by_start.get(id(t))
            if chain is not None:
                if chain.closed:
                    self.closed_loops += 1
                    continue
                effective, through = chain.effective, list(chain.passed_through)
            elif id(t) in in_chain:
                continue
            else:
                effective, through = t, []
            in_code = effective.get("player_in_code")
            out_code = effective.get("player_out_code")
            if in_code is None or out_code is None:
                self.uncoded_moves += 1
                continue
            self.moves.append(_Move(
                manager_key=key,
                gameweek=gameweek,
                kind=effective["kind"],
                player_in=SwapPlayer(in_code, effective["player_in"], effective["player_in_team"]),
                player_out=SwapPlayer(out_code, effective["player_out"], effective["player_out_team"]),
                passed_through=tuple(through),
            ))


    def _squad_before(self, key: int, gameweek: int) -> frozenset[int] | None:
        """The squad a manager held going into `gameweek`, or None across a gap.

        The nearest recorded squad before it, stepping over a Free Hit
        gameweek (a one-week detour whose squad is not recorded). Any other
        gameweek without a recorded squad is a gap: transfers made across it
        cannot be told apart from this gameweek's, so there is no squad to
        check this gameweek's own against.
        """
        squads = self.squads.get(key, {})
        free_hits = self.free_hits.get(key, set())
        for earlier in range(gameweek - 1, 0, -1):
            if earlier in squads:
                return squads[earlier]
            if earlier not in free_hits:
                return None
        return None

    def add_classic_moves(
        self,
        key: int,
        read: ClassicTransferRead,
        *,
        start_gameweek: int,
        through_gameweek: int,
    ) -> None:
        """Collapse one classic manager's transfer history into moves.

        Only gameweeks inside the span are read, and never a Free Hit's. Each
        gameweek is reconciled against the change between the squad held
        before it and the one recorded in it, and is set aside whole, and
        named, when:

        - its transfers do not account for exactly that change;
        - its squad changed and FPL lists no transfer for it at all, which
          is what an empty, truncated or unreadable history looks like; or
        - it has transfers but no recorded squad on one side to check them
          against (`unchecked`), so nothing says they are right.
        """
        from fpl_cli.services.league_season_classic_moves import collapse_gameweek, reconciles

        self.unplaced_transfers += read.unplaced
        squads = self.squads.get(key, {})
        free_hits = self.free_hits.get(key, set())
        for gameweek in sorted(set(read.by_gameweek) | set(squads)):
            if not start_gameweek <= gameweek <= through_gameweek or gameweek in free_hits:
                continue
            before = self._squad_before(key, gameweek)
            after = squads.get(gameweek)
            transfers = read.by_gameweek.get(gameweek)
            if transfers is None:
                if before is not None and after is not None and before != after:
                    self.unreconciled.append((key, gameweek))
                continue
            moves, closed = collapse_gameweek(transfers)
            self.closed_loops += closed
            verdict = reconciles(moves, before, after)
            if verdict is None:
                self.unchecked.append((key, gameweek))
                continue
            if not verdict:
                self.unreconciled.append((key, gameweek))
                continue
            for m in moves:
                self.moves.append(_Move(
                    manager_key=key, gameweek=gameweek, kind="transfer",
                    player_in=m.player_in, player_out=m.player_out,
                    passed_through=m.passed_through, firm=m.firm, group_size=m.group_size,
                ))


# ---------------------------------------------------------------------------
# Measuring
# ---------------------------------------------------------------------------


def check_points(
    ledger: SwapLedger,
    points: Mapping[int, Mapping[int, int]] | None,
    gameweeks: Iterable[int],
) -> SwapCoverage:
    """Which gameweeks' dataset points agree with what the ledger recorded.

    A gameweek is usable when its file was published and every matched squad
    player the ledger recorded that gameweek has the same points in it. One
    disagreement is enough to leave the gameweek out: the file may be a
    snapshot taken before the gameweek's bonus was settled, and then every
    figure in it is suspect, held or not. A gameweek with no recorded squad
    points has nothing to be checked against, so it is left out too, as
    unverified rather than assumed to agree.
    """
    wanted = sorted(set(gameweeks))
    if points is None:
        return SwapCoverage(
            unreachable=True, unpublished=wanted,
            uncoded_moves=ledger.uncoded_moves, closed_loops=ledger.closed_loops,
        )
    usable: list[int] = []
    unpublished: list[int] = []
    unverified: list[int] = []
    disagreeing: dict[int, int] = {}
    for gw in wanted:
        recorded = ledger.ledger_points.get(gw)
        if not recorded:
            unverified.append(gw)
            continue
        published = points.get(gw)
        if not published:
            unpublished.append(gw)
            continue
        wrong = sum(1 for code, pts in recorded.items() if published.get(code, pts) != pts)
        if wrong:
            disagreeing[gw] = wrong
        else:
            usable.append(gw)
    return SwapCoverage(
        usable=usable, unpublished=unpublished, unverified=unverified, disagreeing=disagreeing,
        uncoded_moves=ledger.uncoded_moves, closed_loops=ledger.closed_loops,
    )


def _held_window(
    squads: Mapping[int, frozenset[int]], code: int, start: int, end: int,
) -> tuple[list[int], bool]:
    """The gameweeks from `start` the manager held `code`, and whether he still did at `end`.

    Stops at the first recorded squad without him. A gameweek with no recorded
    squad counts only when a later recorded squad still holds him.
    """
    window: list[int] = []
    pending: list[int] = []
    for gw in range(start, end + 1):
        squad = squads.get(gw)
        if squad is None:
            pending.append(gw)
            continue
        if code not in squad:
            return window, False
        window.extend(pending)
        pending.clear()
        window.append(gw)
    return window, True


def _place_holders(
    squads: Mapping[int, frozenset[int]],
    replaced_by: Mapping[tuple[int, int], int],
    first: int,
    start: int,
    end: int,
) -> tuple[list[tuple[int, int]], int | None, set[tuple[int, int]]]:
    """Who held a squad place each gameweek from `start`, following later moves.

    Returns `(gameweek, code)` pairs, the gameweek the place was lost, if it
    was, and the `(gameweek, code let go)` of every later move the trail
    passed through. A holder missing from a recorded squad hands the place to
    whoever the manager's move that gameweek brought in for him; with no such
    move the place cannot be followed further.
    """
    holder = first
    held: list[tuple[int, int]] = []
    handed_on: set[tuple[int, int]] = set()
    pending: list[int] = []
    for gw in range(start, end + 1):
        squad = squads.get(gw)
        if squad is None:
            pending.append(gw)
            continue
        if holder not in squad:
            successor = replaced_by.get((gw, holder))
            if successor is None or successor not in squad:
                # When he left inside the unrecorded gameweeks is unknown, so
                # none of them is credited to the place.
                return held, gw, handed_on
            held.extend((g, holder) for g in pending)
            handed_on.add((gw, holder))
            holder = successor
        else:
            held.extend((g, holder) for g in pending)
        pending.clear()
        held.append((gw, holder))
    return held, None, handed_on


def _sum(
    points: Mapping[int, Mapping[int, int]], pairs: Iterable[tuple[int, int]],
) -> int | None:
    total = 0
    for gw, code in pairs:
        value = points.get(gw, {}).get(code)
        if value is None:
            return None
        total += value
    return total


def build_swaps(
    ledger: SwapLedger,
    points: Mapping[int, Mapping[int, int]] | None,
    *,
    through_gameweek: int,
    start_gameweek: int,
    names: Mapping[int, str],
    redrafts: Sequence[int] = (),
    unplaced_drafts: int = 0,
    drafts_recorded: bool = True,
) -> LeagueSwaps:
    """Measure every recorded move.

    `redrafts` are the gameweeks a redraft came into force. A move's stay and
    its squad place's trail both end the gameweek before the next one: a
    redraft hands out whole squads with no recorded moves, so a player the
    same manager drafts again is a new holding, not the waiver move's.
    """
    gameweeks = range(start_gameweek, through_gameweek + 1)

    def window_end(gameweek: int) -> int:
        later = [r for r in redrafts if r > gameweek]
        return min(through_gameweek, min(later) - 1) if later else through_gameweek

    coverage = dataclasses.replace(
        check_points(ledger, points, gameweeks),
        unreconciled=sorted(ledger.unreconciled),
        unchecked=sorted(ledger.unchecked),
        transfers_missing=sorted(ledger.transfers_missing),
        transfers_unavailable=ledger.transfers_unavailable,
        unplaced_transfers=ledger.unplaced_transfers,
    )
    usable = set(coverage.usable)
    pts: Mapping[int, Mapping[int, int]] = points or {}

    replaced_by: dict[int, dict[tuple[int, int], int]] = {}
    for move in ledger.moves:
        replaced_by.setdefault(move.manager_key, {})[
            (move.gameweek, move.player_out.code)
        ] = move.player_in.code

    ordered = sorted(ledger.moves, key=lambda m: (m.manager_key, m.gameweek, m.player_in.code))
    trails = {
        id(move): _place_holders(
            ledger.squads.get(move.manager_key, {}), replaced_by.get(move.manager_key, {}),
            move.player_in.code, move.gameweek, window_end(move.gameweek),
        )
        for move in ordered
    }
    # Each later move a place's trail passed through, per manager: a move in
    # this set carries on a place an earlier move had already let go of.
    handed_on: dict[int, set[tuple[int, int]]] = {}
    for move in ordered:
        handed_on.setdefault(move.manager_key, set()).update(trails[id(move)][2])

    measured_moves: list[SwapMove] = []
    for move in ordered:
        squads = ledger.squads.get(move.manager_key, {})
        end = window_end(move.gameweek)
        held, still_held = _held_window(squads, move.player_in.code, move.gameweek, end)
        # A stay cut short by a redraft ended there, whoever the redraft
        # handed him to: he is not still held on the waiver move's account.
        still_held = still_held and end == through_gameweek
        # A Free Hit gameweek's squad was not the one held, so neither side
        # of a move is measured there.
        free_hits = ledger.free_hits.get(move.manager_key, set())
        counted = [gw for gw in held if gw in usable and gw not in free_hits]
        skipped = [gw for gw in held if gw not in usable or gw in free_hits]
        in_points = out_points = value = None
        # No counted gameweek means nothing was measured: a stay whose every
        # gameweek was left out is unknown, not a measured zero.
        if not coverage.unreachable and counted:
            in_points = _sum(pts, ((gw, move.player_in.code) for gw in counted))
            out_points = _sum(pts, ((gw, move.player_out.code) for gw in counted))
            if in_points is not None and out_points is not None:
                value = in_points - out_points

        holders, lost_at, _ = trails[id(move)]
        place = [(gw, code) for gw, code in holders if gw in usable and gw not in free_hits]
        released = place_points = regret = None
        if not coverage.unreachable and place:
            released = _sum(pts, ((gw, move.player_out.code) for gw, _ in place))
            place_points = _sum(pts, place)
            if released is not None and place_points is not None:
                regret = released - place_points
        followed: list[int] = []
        for _, code in holders:
            if not followed or followed[-1] != code:
                followed.append(code)

        measured_moves.append(SwapMove(
            manager_key=move.manager_key,
            manager_name=names.get(move.manager_key, ""),
            gameweek=move.gameweek,
            kind=move.kind,
            player_in=move.player_in,
            player_out=move.player_out,
            passed_through=list(move.passed_through),
            gameweeks=counted,
            skipped_gameweeks=skipped,
            still_held=still_held,
            in_points=in_points,
            out_points=out_points,
            value=value,
            regret=PlaceRegret(
                gameweeks=[gw for gw, _ in place],
                released_points=released,
                place_points=place_points,
                value=regret,
                followed=followed,
                place_lost_at=lost_at,
            ),
            continues_place=(move.gameweek, move.player_out.code)
            in handed_on.get(move.manager_key, set()),
            firm=move.firm,
            group_size=move.group_size,
            week_hit=(
                ledger.hits.get(move.manager_key, {}).get(move.gameweek)
                if ledger.hits.get(move.manager_key) is not None else None
            ),
            wildcard=move.gameweek in ledger.wildcards.get(move.manager_key, set()),
        ))

    set_aside: dict[int, set[int]] = {}
    for key, gw in [*coverage.unreconciled, *coverage.unchecked]:
        set_aside.setdefault(key, set()).add(gw)
    by_manager = {
        key: _summarise(
            sorted(ledger.move_gameweeks.get(key, [])),
            [m for m in measured_moves if m.manager_key == key],
            unreachable=(
                coverage.unreachable
                or coverage.transfers_unavailable is not None
                or key in coverage.transfers_missing
            ),
            hits=(
                sum(ledger.hits[key].values()) if key in ledger.hits else None
            ),
            set_aside=sorted(set_aside.get(key, ())),
        )
        for key in names
    }
    return LeagueSwaps(
        by_manager=by_manager, moves=measured_moves, coverage=coverage,
        redrafts=[r for r in sorted(set(redrafts)) if start_gameweek < r <= through_gameweek],
        unplaced_drafts=unplaced_drafts,
        drafts_recorded=drafts_recorded,
    )


def _rank(move: SwapMove, value: int) -> tuple[int, int, int]:
    return (value, -move.gameweek, -move.player_in.code)


def _summarise(
    gameweeks: list[int], moves: Sequence[SwapMove], *, unreachable: bool, hits: int | None = None,
    set_aside: Sequence[int] = (),
) -> ManagerSwaps:
    valued = [m for m in moves if m.value is not None]
    # Best and worst rest on firm pairings only: an unfirm move's value is
    # partly the order FPL happened to list a group in. Worst needs a second
    # firm move, or the one move would be named as both.
    ranked = [m for m in valued if m.firm]
    values = [m.value for m in valued if m.value is not None]
    wins = sum(1 for v in values if v > 0)
    losses = sum(1 for v in values if v < 0)
    regretted = [m for m in moves if m.regret.value is not None]
    # One regret per squad place: a move that continues a place is covered by
    # the regret of the move that started it.
    places = [m for m in regretted if not m.continues_place]
    regret_values = [m.regret.value for m in places if m.regret.value is not None]
    # A manager whose every transfer gameweek was set aside has no moves here
    # because nothing was measured, which is not the same as having made none.
    unmeasured = unreachable or (bool(set_aside) and not moves)
    total = None if unmeasured or (moves and not valued) else sum(values)
    return ManagerSwaps(
        gameweeks=gameweeks,
        moves=len(moves),
        measured=len(valued),
        total=total,
        wins=wins,
        losses=losses,
        level=len(values) - wins - losses,
        hit_rate=round(wins / len(values), 3) if values else None,
        best=max(ranked, key=lambda m: _rank(m, cast("int", m.value)), default=None),
        worst=min(ranked, key=lambda m: (cast("int", m.value), m.gameweek, m.player_in.code))
        if len(ranked) > 1 else None,
        regret_measured=len(places),
        regret_total=None if unmeasured or (moves and not places) else sum(regret_values),
        # Like best and worst, only a firm pairing can be named: the regret of
        # an unfirm one rests on which of two interchangeable players was sold.
        worst_regret=max(
            (m for m in regretted if m.firm and cast("int", m.regret.value) > 0),
            key=lambda m: _rank(m, cast("int", m.regret.value)),
            default=None,
        ),
        hits=hits,
        # Net only where the gain covers the weeks the hits do: a gameweek set
        # aside, or a move whose gameweek has no recorded hit, leaves it open.
        net_total=(
            None if hits is None or total is None or set_aside
            or any(m.week_hit is None for m in moves)
            else total - hits
        ),
        set_aside=list(set_aside),
    )


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------


def _player(player: SwapPlayer) -> dict[str, object]:
    return {"code": player.code, "name": player.name, "team": player.team}


def _move_ref(move: SwapMove | None, value: int | None) -> dict[str, object] | None:
    if move is None:
        return None
    return {
        "gameweek": move.gameweek,
        "player_in": _player(move.player_in),
        "player_out": _player(move.player_out),
        "value": value,
        # The two sides of the gain, so a best move that is mostly the sold
        # player blanking reads as that.
        "in_points": move.in_points,
        "out_points": move.out_points,
        "wildcard": move.wildcard,
    }


def serialize_manager_swaps(swaps: ManagerSwaps) -> dict[str, object]:
    return {
        "gameweeks": swaps.gameweeks,
        "moves": swaps.moves,
        "measured": swaps.measured,
        "total": swaps.total,
        "wins": swaps.wins,
        "losses": swaps.losses,
        "level": swaps.level,
        "hit_rate": swaps.hit_rate,
        "best": _move_ref(swaps.best, swaps.best.value if swaps.best else None),
        "worst": _move_ref(swaps.worst, swaps.worst.value if swaps.worst else None),
        "regret_measured": swaps.regret_measured,
        "regret_total": swaps.regret_total,
        "worst_regret": _move_ref(
            swaps.worst_regret, swaps.worst_regret.regret.value if swaps.worst_regret else None,
        ),
        "hits": swaps.hits,
        "net_total": swaps.net_total,
        "set_aside": swaps.set_aside,
    }


def serialize_swap_move(move: SwapMove) -> dict[str, object]:
    regret = move.regret
    return {
        "manager_key": move.manager_key,
        "manager_name": move.manager_name,
        "gameweek": move.gameweek,
        "kind": move.kind,
        "player_in": _player(move.player_in),
        "player_out": _player(move.player_out),
        "passed_through": move.passed_through,
        "gameweeks": move.gameweeks,
        "skipped_gameweeks": move.skipped_gameweeks,
        "still_held": move.still_held,
        "continues_place": move.continues_place,
        "firm": move.firm,
        "group_size": move.group_size,
        "week_hit": move.week_hit,
        "wildcard": move.wildcard,
        "in_points": move.in_points,
        "out_points": move.out_points,
        "value": move.value,
        "regret": {
            "gameweeks": regret.gameweeks,
            "released_points": regret.released_points,
            "place_points": regret.place_points,
            "value": regret.value,
            "followed_codes": regret.followed,
            "place_lost_at": regret.place_lost_at,
        },
    }
