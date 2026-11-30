"""Classic transfers as season swap moves (issue #566).

The ledger's classic rows itemise ordinary transfers but not a wildcard or
free-hit week's, and record no confirmation time, so a gameweek's moves come
from FPL's own transfer history (`entry/{id}/transfers/`) instead, one list
per manager. Each gameweek's list is collapsed to the moves it amounts to, the
way the draft side contracts a chain (#522):

- **A chain collapses end to end.** X sold for Y, then Y sold for Z, is Z in
  for X. A player sold and bought back in the same slot is no move at all,
  and one bought back in another slot hands that slot's place to whoever was
  sold to make room: A for B then C for A leaves B in for C.
- **A free hit's transfers are not moves.** They reverse themselves the next
  gameweek, so the caller skips a free-hit gameweek's list entirely.
- **A pairing is firm only when FPL's record settles it.** Which player
  replaced which is only the order FPL lists them in when a manager confirms
  several moves in one position together. Transfers confirmed together share
  a timestamp to within a fraction of a second, so a step is firm when no
  other transfer in its position was confirmed with it, and a collapsed move
  is firm when every step in it was. Firmness is per confirmation, not per
  week: a wildcard confirmed in one sitting leaves every multi-move position
  unfirm, which is the point, as re-pairing those players can move a
  manager's summed value by tens of points; one confirmed over several
  sittings has a firm move wherever a sitting held the only transfer in its
  position.

Every collapsed gameweek is reconciled against the change between the
recorded squads, position for position, before its moves are used: one whose
record does not account for exactly that change is set aside and named,
rather than measured on a pairing that cannot be right. So is a gameweek whose
squad changed with no transfer listed, and one with transfers but no recorded
squad on one side to check them against (`unchecked`): a gameweek the ledger
holds only coarsely cannot say whether it was a free hit.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from fpl_cli.services.league_history import LeagueHistoryError, LeagueHistoryStore
from fpl_cli.services.league_history_drafts import api_id, api_time
from fpl_cli.services.league_season_swaps import SwapPlayer

# Transfers confirmed together share a timestamp to a fraction of a second;
# separate confirmations are seconds apart at the very least.
CONFIRMATION_WINDOW = timedelta(seconds=1)


@dataclass(frozen=True)
class ClassicPlayer:
    """What a main-game element id is, for the season the transfers belong to."""

    code: int
    name: str
    team: str
    position: str


@dataclass(frozen=True)
class ClassicTransfer:
    gameweek: int
    time: datetime
    player_out: SwapPlayer
    player_in: SwapPlayer
    position: str


@dataclass(frozen=True)
class ClassicMove:
    """One move a gameweek's transfers amount to."""

    gameweek: int
    player_out: SwapPlayer
    player_in: SwapPlayer
    position: str
    firm: bool
    passed_through: tuple[str, ...]
    # How many collapsed moves share this move's position that gameweek.
    group_size: int = 1


@dataclass
class ClassicTransferRead:
    """One manager's transfer history, translated and grouped by gameweek."""

    by_gameweek: dict[int, list[ClassicTransfer]] = field(default_factory=dict)
    # Rows naming an element id the season's player list does not hold, or
    # missing an id, gameweek or time: left out, and counted.
    unplaced: int = 0


def read_classic_transfers(
    rows: Iterable[Mapping[str, object]], players: Mapping[int, ClassicPlayer],
) -> ClassicTransferRead:
    read = ClassicTransferRead()
    for row in rows:
        if not isinstance(row, Mapping):
            read.unplaced += 1
            continue
        gameweek = api_id(row.get("event"))
        time = api_time(row.get("time"))
        out_id, in_id = api_id(row.get("element_out")), api_id(row.get("element_in"))
        out_player = players.get(out_id) if out_id is not None else None
        in_player = players.get(in_id) if in_id is not None else None
        if gameweek is None or time is None or out_player is None or in_player is None:
            read.unplaced += 1
            continue
        read.by_gameweek.setdefault(gameweek, []).append(ClassicTransfer(
            gameweek=gameweek,
            time=time,
            player_out=SwapPlayer(out_player.code, out_player.name, out_player.team),
            player_in=SwapPlayer(in_player.code, in_player.name, in_player.team),
            position=in_player.position,
        ))
    return read


@dataclass
class _Place:
    origin: SwapPlayer
    firm: bool
    through: list[str]
    position: str


def _confirmations(transfers: Sequence[ClassicTransfer]) -> list[list[ClassicTransfer]]:
    ordered = sorted(transfers, key=lambda t: (t.time, t.player_out.code, t.player_in.code))
    groups: list[list[ClassicTransfer]] = []
    for transfer in ordered:
        if groups and transfer.time - groups[-1][0].time < CONFIRMATION_WINDOW:
            groups[-1].append(transfer)
        else:
            groups.append([transfer])
    return groups


def collapse_gameweek(transfers: Sequence[ClassicTransfer]) -> tuple[list[ClassicMove], int]:
    """The moves one manager's gameweek of transfers amounts to, and its closed loops.

    Replays the transfers in the order they were confirmed. Each player
    brought in holds a place that remembers who was sold to open it; selling
    him on passes the place to his replacement, and buying back the player a
    place was opened for closes it.
    """
    places: dict[int, _Place] = {}
    closed = 0
    for group in _confirmations(transfers):
        crowded = {t.position for t in group if sum(o.position == t.position for o in group) > 1}
        for t in group:
            step_firm = t.position not in crowded
            place = places.pop(t.player_out.code, None)
            if place is None:
                place = _Place(t.player_out, step_firm, [], t.position)
            else:
                place.firm = place.firm and step_firm
                place.through.append(t.player_out.name)
            if t.player_in.code == place.origin.code:
                closed += 1
                continue
            # Bought back a player another place was opened for: that place's
            # holder stays, and it now stands for whoever was sold here.
            reopened = next(
                (code for code, p in places.items() if p.origin.code == t.player_in.code), None,
            )
            if reopened is not None:
                other = places[reopened]
                other.origin = place.origin
                other.firm = False
                other.through.extend([*place.through, t.player_in.name])
                continue
            places[t.player_in.code] = place

    moves: list[ClassicMove] = []
    for code, place in places.items():
        moves.append(ClassicMove(
            gameweek=transfers[0].gameweek if transfers else 0,
            player_out=place.origin,
            player_in=next(
                t.player_in for t in transfers if t.player_in.code == code
            ),
            position=place.position,
            firm=place.firm,
            passed_through=tuple(place.through),
        ))
    sizes = {pos: sum(m.position == pos for m in moves) for pos in {m.position for m in moves}}
    moves = [
        ClassicMove(
            gameweek=m.gameweek, player_out=m.player_out, player_in=m.player_in,
            position=m.position, firm=m.firm,
            passed_through=m.passed_through, group_size=sizes[m.position],
        )
        for m in sorted(moves, key=lambda m: (m.position, m.player_in.code))
    ]
    return moves, closed


def reconciles(
    moves: Sequence[ClassicMove], before: frozenset[int] | None, after: frozenset[int] | None,
) -> bool | None:
    """Whether the collapsed moves account for exactly the change of squad.

    None when either squad was not recorded, so there is nothing to check
    against.
    """
    if before is None or after is None:
        return None
    outs = {m.player_out.code for m in moves}
    ins = {m.player_in.code for m in moves}
    return outs == set(before - after) and ins == set(after - before)


def classic_entry_ids(store: LeagueHistoryStore, through_gameweek: int) -> dict[int, int]:
    """Every classic manager recorded through a gameweek, manager key to FPL entry id.

    A classic manager's ledger key is their entry id already; the recorded
    `entry_id` is preferred where a row carries one. Unreadable gameweeks are
    skipped here and named by the season sweep.
    """
    entries: dict[int, int] = {}
    for gameweek in store.captured_gameweeks():
        if gameweek > through_gameweek:
            break
        try:
            resolved = store.resolved_gameweek(gameweek)
        except LeagueHistoryError:
            continue
        for key, row in resolved.items():
            entries[key] = row.entry_id if row.entry_id is not None else key
    return entries
