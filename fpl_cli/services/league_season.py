"""Season-to-date league measures, folded out of the league-history ledger (issue #566).

`league-recap` answers "what happened this week" and `league-fines` "who owes
what". This module answers "how has the season gone" with deterministic,
name-free arithmetic over rows the ledger already holds -- slice 1 of #566,
which needs no data source beyond it:

- **Score spread**: mean, best, worst and standard deviation of each
  manager's gameweek scores.
- **All-play record**: every manager against every other, every gameweek.
- **Points left on the bench** (hindsight): the best valid eleven from the
  recorded fifteen, minus what counted, as `best_xi_selection` measures it
  for `league-recap`'s Biggest Bench award -- so the two never disagree.
- **Keeper choice**: the points from the keeper picked against the one
  benched, and how often the benched one outscored him.
- **Players used**, and starters who returned one point or fewer.
- **Ownership spells** (draft): who held each player, and for which
  gameweeks.
- **Contested claims** (draft): a player more than one manager claimed in a
  gameweek, and who got him.
- **Swap value and squad-place regret** (draft, slices 2 and 3): what each
  completed move gained over the gameweeks the incoming player stayed, and
  what the dropped player has scored since against everything his squad place
  produced. The one measure that needs points for players outside every
  squad, which the caller fetches and passes in (`league_season_swaps`).

It reads the same way `league_history_fines` does -- `captured_gameweeks()`
then `resolved_gameweek()`, which resolves duplicate rows per R3 -- and for
the same reason: a reader that walks raw lines instead concludes things the
resolved rows contradict (the vault prototype found "no lost claims" in
gameweeks that had them). No persistence of its own.

Rules this module holds to:

- **A gameweek that could not be measured is named, never scored as zero.**
  Every per-manager measure carries the gameweeks it covers, and the span's
  gaps (never captured, unreadable, reaching nobody, coarse) come back as
  finished sentences in `qualifiers`, the way the fines tally does it.
- **Scores are net of transfer hits**, the figure the league table moves on
  and the one the counters' gameweek streaks compare (`_net_gw_points`).
  A draft row has no hit, so its score is its gross.
- **An unknown-status row (R19) is no score.** The classic one records the
  standings figure for a manager the capture never reached; it is good
  enough to rank a gameweek on, but a season's spread or all-play built on it
  would mix measured and borrowed numbers, so it is left out and the
  gameweek named as a gap for that manager.
- **Nothing assumes a small league.** All-play is pairwise and the output is
  ordered by the measures themselves, never by arrival order: the standings
  endpoint reorders every gameweek, and a stable sort over it leaks that
  order into which of two tied rows comes first.
"""

from __future__ import annotations

import dataclasses
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fpl_cli.models.league_history import (
    CaptureStatus,
    FidelityTier,
    LeagueFormat,
    LeagueHistoryRow,
    LedgerLostClaim,
    LedgerPlayer,
)
from fpl_cli.services.best_xi import best_xi_selection
from fpl_cli.services.league_history import LeagueHistoryError, LeagueHistoryStore
from fpl_cli.services.league_history_drafts import held_draft_gameweeks, recorded_drafts
from fpl_cli.services.league_season_draft import (
    DraftElement,
    DraftHold,
    DraftMeasures,
    ListedDraft,
    build_draft_measures,
    serialize_draft_hold,
)
from fpl_cli.services.league_season_swaps import (
    POINTS_SOURCE,
    LeagueSwaps,
    ManagerSwaps,
    SwapLedger,
    build_swaps,
    serialize_manager_swaps,
)
from fpl_cli.utils.gameweek import format_gameweek_list

if TYPE_CHECKING:
    from fpl_cli.cli._league_recap_types import RecapManagerPlayer
    from fpl_cli.services.league_season_classic_moves import ClassicTransferRead

# A starter at or under this many points "returned one point or fewer": an
# appearance, nothing more.
LOW_RETURN_POINTS = 1

# Which measures are judged with hindsight, so every surface can label them:
# the bench reselects the eleven on the points it went on to score, and the
# keeper measure asks whether the other keeper went on to score more.
HINDSIGHT_MEASURES = ("bench", "keeper")

# Beneath the draft-and-hold table as its legend, and in `qualifiers` for the
# JSON, which has no table. The table renderer leaves it out of the notices
# it prints so it isn't said twice.
DRAFT_HINDSIGHT_NOTE = (
    "Draft-and-hold is hindsight on both sides: the best valid eleven each gameweek from "
    "the fifteen drafted, against the same from the squad held. Positive means the "
    "squad built since the draft did better. A redraft starts a fresh baseline."
)


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GameweekScore:
    gameweek: int
    points: int


@dataclass(frozen=True)
class ScoreSpread:
    """A manager's gameweek scores, net of hits, over the gameweeks named.

    `stdev` is the population standard deviation (divide by n), and None
    below two scores: one gameweek says nothing about consistency.
    """

    gameweeks: list[int]
    mean: float | None
    best: GameweekScore | None
    worst: GameweekScore | None
    stdev: float | None


@dataclass(frozen=True)
class AllPlayRecord:
    """Every other measured manager, every measured gameweek.

    A gameweek counts only where this manager has a score; each opponent
    counts only where they do too, so `wins + draws + losses` is the number of
    pairings actually compared, not `gameweeks * (managers - 1)`.
    """

    gameweeks: list[int]
    wins: int
    draws: int
    losses: int

    @property
    def played(self) -> int:
        return self.wins + self.draws + self.losses

    @property
    def win_share(self) -> float | None:
        """Wins plus half the draws, over pairings played."""
        if not self.played:
            return None
        return (self.wins + self.draws / 2) / self.played


@dataclass(frozen=True)
class BenchLosses:
    """Points the best valid eleven would have added (hindsight).

    `points` is None when no gameweek could be measured, never a zero that
    reads as a manager who left nothing behind.
    """

    gameweeks: list[int]
    points: int | None
    worst: GameweekScore | None


@dataclass(frozen=True)
class KeeperChoice:
    """The keeper started against the one benched, in gameweeks with one of each.

    Judged with hindsight, like the bench: whether the benched keeper
    outscored him is only known afterwards. `bench_keeper_came_on` counts
    the gameweeks the benched keeper was auto-subbed in, so his points
    counted anyway; they still appear under `benched_points` because the
    choice was the other keeper.
    """

    gameweeks: list[int]
    started_points: int
    benched_points: int
    benched_outscored: int
    bench_keeper_came_on: int


@dataclass(frozen=True)
class PlayersUsed:
    """Distinct players held, and starters who returned a point or fewer.

    Two coverage lists, because the two halves read different things:

    - `used` counts distinct player codes across the squads in
      `squad_gameweeks`, every recorded squad except a Free Hit's, which is
      a one-week squad and would push everyone's count up by most of
      fifteen; those weeks are in `free_hit_gameweeks`. `unresolved` counts
      squad entries with no code over the same weeks -- per entry per
      gameweek, since a player with no code cannot be told apart or
      together. `used` is None when no squad was recorded.
    - `starts` and `low_return_starts` count starters whose points counted,
      over `gameweeks`: the recorded squads with no unmatched draft player,
      whose zero would be false. A starter whose club had no fixture is in
      neither -- his zero was never a chance -- and is counted in
      `no_fixture_starts` instead.
    """

    gameweeks: list[int]
    squad_gameweeks: list[int]
    free_hit_gameweeks: list[int]
    used: int | None
    unresolved: int
    starts: int
    low_return_starts: int
    no_fixture_starts: int


@dataclass(frozen=True)
class ManagerSeason:
    manager_key: int
    manager_name: str
    first_recorded_gameweek: int | None
    last_recorded_gameweek: int | None
    # Gameweeks inside their recorded span with no measured score: an
    # unknown-status row, or a gameweek holding rows for others but none for
    # them.
    unmeasured_gameweeks: list[int]
    scores: ScoreSpread
    all_play: AllPlayRecord
    bench: BenchLosses
    keeper: KeeperChoice
    players: PlayersUsed
    # Draft only; None for classic, which has no swap measure yet.
    swaps: ManagerSwaps | None = None
    # Draft only: the best eleven from their drafted fifteen against the
    # squad held (slice 4).
    draft_hold: DraftHold | None = None


@dataclass(frozen=True)
class OwnershipSpell:
    """One unbroken hold of a player by one manager.

    A gameweek with no recorded squad for that manager does not break a
    spell -- nothing says he left -- but it is not counted in
    `gameweeks_observed` either.
    """

    manager_key: int
    manager_name: str
    first_gameweek: int
    last_gameweek: int
    gameweeks_observed: int


@dataclass(frozen=True)
class PlayerOwnership:
    code: int
    name: str
    position: str
    spells: list[OwnershipSpell]


@dataclass(frozen=True)
class LosingClaim:
    manager_key: int
    manager_name: str
    priority: int | None


@dataclass(frozen=True)
class ContestedClaim:
    """A player claimed by two or more managers in one gameweek.

    `winner_manager_key` is None when the ledger records the lost claims but
    no row records the move that beat them -- the winner's row was unknown,
    or the player went to a manager the capture did not reach.
    """

    gameweek: int
    code: int
    name: str
    team: str
    winner_manager_key: int | None
    winner_manager_name: str | None
    losers: list[LosingClaim]

    @property
    def claimants(self) -> int:
        return len(self.losers) + (1 if self.winner_manager_key is not None else 0)


@dataclass(frozen=True)
class SeasonGaps:
    uncaptured: list[int] = field(default_factory=list)
    unreadable: list[int] = field(default_factory=list)
    unreached: list[int] = field(default_factory=list)
    # Holding at least one coarse row: headline numbers only, so the squad
    # measures could not be taken there for those managers.
    coarse: list[int] = field(default_factory=list)
    # Draft: holding at least one row whose `lost_claims` is None -- one
    # written before they were recorded, or one that never reached its
    # manager -- so a contest there is unknown rather than absent. A gameweek
    # that reached nobody is in `unreached` instead.
    claims_unrecorded: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class LeagueSeason:
    season: str
    fpl_format: LeagueFormat
    league_id: int
    start_gameweek: int
    through_gameweek: int
    managers: list[ManagerSeason]
    gaps: SeasonGaps
    # Draft only; None for classic, where neither measure applies.
    ownership: list[PlayerOwnership] | None
    contested_claims: list[ContestedClaim] | None
    qualifiers: list[str]
    # Draft only, like ownership.
    swaps: LeagueSwaps | None = None
    # Draft only: the measures against each recorded draft.
    draft: DraftMeasures | None = None

    @property
    def has_records(self) -> bool:
        return bool(self.managers)


# ---------------------------------------------------------------------------
# Reading one row
# ---------------------------------------------------------------------------


def _net_score(row: LeagueHistoryRow) -> int | None:
    """The gameweek score, net of any hit, or None where none was measured."""
    if row.capture_status is not CaptureStatus.OK or row.gross_points is None:
        return None
    return row.gross_points - (row.transfer_cost or 0)


def _has_squad(row: LeagueHistoryRow) -> bool:
    return (
        row.capture_status is CaptureStatus.OK
        and row.tier is FidelityTier.DETAILED
        and bool(row.squad)
    )


def _started(player: LedgerPlayer) -> bool:
    """Named in the starting eleven.

    The ledger records who counted, not the slot, so the eleven is read back:
    a player who counted and did not come off the bench (an auto-sub or a
    Bench Boost bench slot) started, and so did one auto-subbed out, who
    counts in classic for nothing and in draft for his own zero.
    """
    if player.auto_sub_out:
        return True
    return player.contributed and not player.auto_sub_in and not player.is_bench_boost_player


def _as_recap_player(player: LedgerPlayer) -> RecapManagerPlayer:
    """The ledger's squad entry in the shape `best_xi_selection` reads."""
    return {
        "name": player.name,
        "team": player.team,
        "position": player.position,
        "code": player.code,
        "points": player.points,
        "is_captain": player.is_captain,
        "is_vice_captain": player.is_vice_captain,
        "contributed": player.contributed,
        "is_bench_boost_player": player.is_bench_boost_player,
        "auto_sub_in": player.auto_sub_in,
        "auto_sub_out": player.auto_sub_out,
        "red_cards": player.red_cards,
        "unmatched": player.unmatched,
        "had_fixture": player.had_fixture,
    }


def _captain_played(row: LeagueHistoryRow) -> bool:
    """Whether the captain's own points were the doubled ones.

    The recorded captaincy says so directly where it was captured; otherwise
    the squad does, since a captain who played counted.
    """
    if row.captain is not None and row.captain.played is not None:
        return row.captain.played
    return any(p.is_captain and p.contributed for p in row.squad)


def _bench_gain(row: LeagueHistoryRow) -> int:
    squad = [_as_recap_player(p) for p in row.squad]
    return best_xi_selection(squad, captain_played=_captain_played(row)).gain


# ---------------------------------------------------------------------------
# Sweep state
# ---------------------------------------------------------------------------


@dataclass
class _Manager:
    manager_key: int
    manager_name: str
    first_recorded: int | None = None
    last_recorded: int | None = None
    scores: dict[int, int] = field(default_factory=dict)
    bench: dict[int, int] = field(default_factory=dict)
    keeper_gameweeks: list[int] = field(default_factory=list)
    keeper_started: int = 0
    keeper_benched: int = 0
    keeper_outscored: int = 0
    keeper_came_on: int = 0
    squad_gameweeks: list[int] = field(default_factory=list)
    free_hit_gameweeks: list[int] = field(default_factory=list)
    codes_used: set[int] = field(default_factory=set)
    unresolved: int = 0
    points_gameweeks: list[int] = field(default_factory=list)
    starts: int = 0
    low_return_starts: int = 0
    no_fixture_starts: int = 0
    wins: int = 0
    draws: int = 0
    losses: int = 0


@dataclass
class _OpenSpell:
    manager_key: int
    first: int
    last: int
    observed: int


def _record_squad(acc: _Manager, row: LeagueHistoryRow, gameweek: int) -> None:
    if row.active_chip == "freehit":
        acc.free_hit_gameweeks.append(gameweek)
    else:
        acc.squad_gameweeks.append(gameweek)
        for player in row.squad:
            if player.code is None:
                acc.unresolved += 1
            else:
                acc.codes_used.add(player.code)

    # A draft player the main game could not match carries a false zero, so
    # nothing that reads points can be measured from this squad.
    if any(p.unmatched for p in row.squad):
        return

    acc.points_gameweeks.append(gameweek)
    for player in row.squad:
        if not _started(player) or player.auto_sub_out:
            continue
        if not player.had_fixture:
            acc.no_fixture_starts += 1
        else:
            acc.starts += 1
            if player.points <= LOW_RETURN_POINTS:
                acc.low_return_starts += 1

    acc.bench[gameweek] = _bench_gain(row)

    # Bench Boost counts both keepers, so no choice was made between them.
    if row.active_chip == "bboost":
        return
    keepers = [p for p in row.squad if p.position == "GK"]
    started = [p for p in keepers if _started(p)]
    benched = [p for p in keepers if not _started(p)]
    if len(started) != 1 or len(benched) != 1:
        return
    acc.keeper_gameweeks.append(gameweek)
    acc.keeper_started += started[0].points
    acc.keeper_benched += benched[0].points
    if benched[0].points > started[0].points:
        acc.keeper_outscored += 1
    if benched[0].auto_sub_in:
        acc.keeper_came_on += 1


def _fold_all_play(accumulators: dict[int, _Manager], scores: dict[int, int]) -> None:
    for key, points in scores.items():
        acc = accumulators[key]
        for other_key, other in scores.items():
            if other_key == key:
                continue
            if points > other:
                acc.wins += 1
            elif points == other:
                acc.draws += 1
            else:
                acc.losses += 1


def _fold_spells(
    row: LeagueHistoryRow,
    gameweek: int,
    observed: dict[int, set[int]],
    open_spells: dict[tuple[int, int], _OpenSpell],
    closed: dict[int, list[_OpenSpell]],
    latest: dict[int, LedgerPlayer],
) -> int:
    """Extend or open each held player's spell; return the places with no code."""
    key = row.manager_key
    uncoded = 0
    for player in row.squad:
        if player.code is None:
            uncoded += 1
            continue
        latest[player.code] = player
        spell_key = (player.code, key)
        spell = open_spells.get(spell_key)
        if spell is not None and all(
            g not in observed[key] for g in range(spell.last + 1, gameweek)
        ):
            spell.last = gameweek
            spell.observed += 1
            continue
        if spell is not None:
            closed.setdefault(player.code, []).append(spell)
        open_spells[spell_key] = _OpenSpell(key, gameweek, gameweek, 1)
    return uncoded


def _priority_rank(priority: int | None) -> tuple[bool, int]:
    """First choice first; a free-agent claim, which carries no priority, last."""
    return (priority is None, priority or 0)


def _contested_claims(
    gameweek: int,
    resolved: dict[int, LeagueHistoryRow],
    names: dict[int, str],
) -> tuple[list[ContestedClaim], int]:
    """Group a gameweek's lost claims by player, and find who got each.

    The same races `contested_draft_claims()` in `_league_recap_types.py`
    finds for the weekly recap (issue #330), read off resolved ledger rows and
    keyed by manager rather than display name, so two managers sharing a name
    stay two. Its rules hold here too: a manager who lost several claims on
    one player wanted him once, at the best priority they gave him; the
    winner is whoever's accepted move brought him in, the one whose kind
    matches the beaten claims where the feed holds more than one; the winner
    is never also among the beaten; and a race with nobody beaten is none.

    Returns the claims and how many lost claims carried no player code:
    those cannot be grouped with anyone else's without joining on a name.
    """
    wanted: dict[int, dict[int, LedgerLostClaim]] = {}
    uncoded = 0
    for key, row in sorted(resolved.items()):
        for claim in row.lost_claims or ():
            code = claim.player_in_code
            if code is None:
                uncoded += 1
                continue
            mine = wanted.setdefault(code, {})
            known = mine.get(key)
            if known is None or _priority_rank(claim.priority) < _priority_rank(known.priority):
                mine[key] = claim

    accepted: dict[int, list[tuple[int, str]]] = {}
    for key, row in sorted(resolved.items()):
        if row.capture_status is not CaptureStatus.OK:
            continue
        for move in row.transactions:
            if move.player_in_code in wanted:
                accepted.setdefault(move.player_in_code, []).append((key, move.kind))

    claims: list[ContestedClaim] = []
    for code, by_manager in wanted.items():
        kinds = {c.kind for c in by_manager.values()}
        moves = accepted.get(code, [])
        winner = next((k for k, kind in moves if kind in kinds), moves[0][0] if moves else None)
        beaten = sorted(
            ((k, c) for k, c in by_manager.items() if k != winner),
            key=lambda pair: (_priority_rank(pair[1].priority), pair[0]),
        )
        if not beaten:
            continue
        label = next(iter(by_manager.values()))
        claims.append(ContestedClaim(
            gameweek=gameweek,
            code=code,
            name=label.player_in,
            team=label.player_in_team,
            winner_manager_key=winner,
            winner_manager_name=names.get(winner) if winner is not None else None,
            losers=[
                LosingClaim(manager_key=k, manager_name=names.get(k, ""), priority=c.priority)
                for k, c in beaten
            ],
        ))
    claims.sort(key=lambda c: (
        c.gameweek,
        -c.claimants,
        tuple(_priority_rank(loser.priority) for loser in c.losers),
        c.name,
        c.code,
    ))
    return claims, uncoded


# ---------------------------------------------------------------------------
# Qualifiers
# ---------------------------------------------------------------------------


def _qualifiers(
    gaps: SeasonGaps,
    managers: list[ManagerSeason],
    start_gameweek: int,
    *,
    unresolved_claims: int,
    uncoded_holdings: int,
    is_draft: bool,
) -> list[str]:
    lines: list[str] = []
    if gaps.uncaptured:
        lines.append(
            f"{format_gameweek_list(gaps.uncaptured)} was never captured, so no measure "
            f"counts it for anyone.",
        )
    if gaps.unreadable:
        lines.append(
            f"{format_gameweek_list(gaps.unreadable)} could not be read and is left out; move "
            f"the file aside and re-run the recap to recapture it.",
        )
    if gaps.unreached:
        lines.append(
            f"{format_gameweek_list(gaps.unreached)} was captured but reached nobody, so no "
            f"measure counts it; re-run the recap to retry it.",
        )
    if gaps.coarse:
        lines.append(
            f"{format_gameweek_list(gaps.coarse)} holds headline numbers only for some "
            f"managers, so bench, keeper and player measures skip it for them.",
        )
    if is_draft and gaps.claims_unrecorded:
        lines.append(
            f"{format_gameweek_list(gaps.claims_unrecorded)} holds no record of lost claims, so "
            f"a contest there is unknown, not absent; 'fpl league-recap --backfill-detail' "
            f"re-records them while the feed still serves the gameweek.",
        )
    if unresolved_claims:
        lines.append(
            f"{unresolved_claims} lost claim(s) name a player with no code and are left out of "
            f"the contested claims.",
        )
    if uncoded_holdings:
        lines.append(
            f"{uncoded_holdings} recorded squad place(s) hold a player with no code and are left "
            f"out of the ownership spells.",
        )
    for manager in managers:
        joined = manager.first_recorded_gameweek
        if joined is not None and joined > start_gameweek:
            lines.append(
                f"{manager.manager_name}: recorded history begins at GW{joined}, so their "
                f"measures cover fewer gameweeks.",
            )
        if manager.unmeasured_gameweeks:
            lines.append(
                f"{manager.manager_name}: no score was measured in "
                f"{format_gameweek_list(manager.unmeasured_gameweeks)}, so nobody's all-play "
                f"counts a pairing with them there.",
            )
    armband = "" if is_draft else ", with the armband left where it was"
    lines.append(
        "Points left on the bench are hindsight: the best valid eleven from the recorded "
        f"squad on the points it scored, any formation{armband}. "
        "Whether the benched keeper outscored the one started is hindsight too.",
    )
    return lines


def _swap_qualifiers(swaps: LeagueSwaps) -> list[str]:
    coverage = swaps.coverage
    lines: list[str] = []
    if coverage.transfers_unavailable:
        lines.append(coverage.transfers_unavailable)
    if coverage.unreachable:
        lines.append(
            f"Swap value and squad-place regret need every player's points, from {POINTS_SOURCE}, "
            f"which could not be fetched; they are left out rather than scored as zero.",
        )
        return lines
    if coverage.unpublished:
        lines.append(
            f"{format_gameweek_list(coverage.unpublished)} has no published player points yet, so "
            f"swap value and regret leave it out on both sides of every move.",
        )
    if coverage.unverified:
        lines.append(
            f"{format_gameweek_list(coverage.unverified)}: no recorded squads, so there is nothing "
            f"to check the player points against; swap value and regret leave it out on both "
            f"sides of every move.",
        )
    for gameweek, count in sorted(coverage.disagreeing.items()):
        lines.append(
            f"GW{gameweek}: the player points dataset disagrees with the recorded squads for "
            f"{count} player(s), so swap value and regret leave it out on both sides of every "
            f"move.",
        )
    if coverage.transfers_missing:
        lines.append(
            f"{len(coverage.transfers_missing)} manager(s)' transfer history could not be "
            f"fetched, so their swap measures are left out rather than scored as zero.",
        )
    if coverage.unreconciled:
        lines.append(
            f"{len(coverage.unreconciled)} manager-gameweek(s) "
            f"({format_gameweek_list(gw for _, gw in coverage.unreconciled)}): the transfers FPL "
            f"lists don't account for the change of recorded squad, or none are listed for a "
            f"gameweek whose squad changed, so those moves are set aside rather than measured "
            f"on a pairing that can't be right.",
        )
    if coverage.unchecked:
        lines.append(
            f"{len(coverage.unchecked)} manager-gameweek(s) "
            f"({format_gameweek_list(gw for _, gw in coverage.unchecked)}) have transfers but no "
            f"recorded squad on one side to check them against (that gameweek, or the one "
            f"before it, was not captured in detail), so those moves are set aside rather than "
            f"measured unchecked.",
        )
    if coverage.unreconciled or coverage.unchecked:
        lines.append(
            "A manager with a gameweek set aside has no net: the hits are known and the gain is "
            "not, so the two would not cover the same gameweeks.",
        )
    if coverage.unplaced_transfers:
        lines.append(
            f"{coverage.unplaced_transfers} transfer(s) name a player this season's list doesn't "
            f"hold and are left out.",
        )
    if any(not m.firm for m in swaps.moves):
        lines.append(
            "A transfer is firm when FPL's record settles which player replaced which: no other "
            "move in its position was confirmed with it. Moves confirmed together in one "
            "position pair in the order FPL lists them, so they count towards totals but never "
            "as a best or worst move. A wildcard confirmed in more than one sitting can still "
            "have firm moves, and a best or worst move made in a wildcard week is marked (WC).",
        )
    if coverage.uncoded_moves:
        lines.append(
            f"{coverage.uncoded_moves} move(s) name a player with no code and are left out of the "
            f"swap measures.",
        )
    if swaps.redrafts:
        lines.append(
            f"A redraft came into force in {format_gameweek_list(swaps.redrafts)}, so every "
            f"move's stay and squad-place trail ends the gameweek before it; a player drafted "
            f"again is a new holding, not the earlier move's.",
        )
    if swaps.unplaced_drafts:
        lines.append(
            f"{swaps.unplaced_drafts} saved draft record(s) can't be read or don't say which "
            f"gameweek they came into force, so a redraft there could not be placed and swap "
            f"windows may run across it.",
        )
    if not swaps.drafts_recorded:
        lines.append(
            "No draft is recorded for this season, so a redraft could not be seen; if one was "
            "held, swap windows run across it.",
        )
    if swaps.moves:
        lines.append(
            "Swap value counts the incoming player's points, bench included, while he stayed "
            "in the squad, against the outgoing player's over the same gameweeks; a chain of "
            "moves in one gameweek counts as the one move it amounts to. Regret follows the "
            "squad place through later moves until it can no longer be traced, and the "
            "total counts each squad place once.",
        )
    return lines


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def build_league_season(
    store: LeagueHistoryStore,
    through_gameweek: int,
    *,
    swap_points: Mapping[int, Mapping[int, int]] | None = None,
    classic_transfers: Mapping[int, ClassicTransferRead] | None = None,
    transfers_unavailable: str | None = None,
    draft_elements: Mapping[int, DraftElement] | None = None,
    draft_elements_unavailable: bool = False,
    listed_drafts: Sequence[ListedDraft] | None = None,
    listed_drafts_unavailable: bool = False,
) -> LeagueSeason:
    """Fold one partition's ledger into season-to-date measures.

    The span starts at the partition's earliest captured gameweek, which
    never invents a gap before the league's own first row. Never raises for a
    store problem: an unreadable gameweek is named in the qualifiers and left
    out, as every other ledger reader does (R4).

    `swap_points` is each gameweek's points per player code, for every player
    whether held or not (`CoreInsightsClient.get_gameweek_points`). A draft
    league's swap measures read it; None means it could not be had, and the
    swap measures say so rather than scoring anything as zero.

    A classic league's swap measures also need each manager's transfer
    history, keyed by manager key (`read_classic_transfers`); a manager missing
    from it is named. `transfers_unavailable` is the sentence saying why none
    could be read at all. Leaving both unset leaves a classic league without
    swap measures.

    A draft league's measures against the draft read `draft_elements`, the
    draft game's element ids to the main game's players, since the saved
    picks name draft ids. They run when it is given, or when
    `draft_elements_unavailable` says it could not be read, in which case
    every draft is named as unmeasured. `listed_drafts` are the drafts the
    league details say were held, so one with no saved snapshot is named and
    still ends the draft before it; `listed_drafts_unavailable` says the list
    could not be read, which is then said rather than read as no such draft.
    """
    is_draft = store.fpl_format == "draft"
    captured = [gw for gw in store.captured_gameweeks() if gw <= through_gameweek]
    captured_set = set(captured)
    start_gameweek = captured[0] if captured else 1

    accumulators: dict[int, _Manager] = {}
    uncaptured: list[int] = []
    unreadable: list[int] = []
    unreached: list[int] = []
    coarse: list[int] = []
    claims_unrecorded: list[int] = []
    populated: list[int] = []

    observed: dict[int, set[int]] = {}
    open_spells: dict[tuple[int, int], _OpenSpell] = {}
    closed_spells: dict[int, list[_OpenSpell]] = {}
    latest_player: dict[int, LedgerPlayer] = {}
    contested: list[ContestedClaim] = []
    unresolved_claims = 0
    uncoded_holdings = 0
    swap_ledger = SwapLedger()

    for gameweek in range(start_gameweek, through_gameweek + 1):
        if gameweek not in captured_set:
            uncaptured.append(gameweek)
            continue
        try:
            resolved = store.resolved_gameweek(gameweek)
        except LeagueHistoryError as exc:
            store.log_unreadable(gameweek, exc, context="left out of the season measures")
            unreadable.append(gameweek)
            continue
        if not resolved:
            uncaptured.append(gameweek)
            continue
        reached_nobody = all(
            r.capture_status is CaptureStatus.UNKNOWN for r in resolved.values()
        )
        if reached_nobody:
            unreached.append(gameweek)
        populated.append(gameweek)

        scores: dict[int, int] = {}
        for key, row in sorted(resolved.items()):
            acc = accumulators.get(key)
            if acc is None:
                acc = accumulators[key] = _Manager(key, row.manager_name)
            acc.manager_name = row.manager_name
            if acc.first_recorded is None:
                acc.first_recorded = gameweek
            acc.last_recorded = gameweek

            score = _net_score(row)
            if score is not None:
                scores[key] = score
                acc.scores[gameweek] = score
            if row.capture_status is CaptureStatus.OK and row.tier is FidelityTier.COARSE:
                if gameweek not in coarse:
                    coarse.append(gameweek)
            if _has_squad(row):
                _record_squad(acc, row, gameweek)
                observed.setdefault(key, set()).add(gameweek)

        _fold_all_play(accumulators, scores)
        swap_ledger.record_gameweek(gameweek, resolved)

        if is_draft:
            # An unknown row's claims are as unknown as one written before
            # they were recorded; a gameweek that reached nobody is already
            # stated as such.
            if not reached_nobody and any(r.lost_claims is None for r in resolved.values()):
                claims_unrecorded.append(gameweek)
            names = {k: r.manager_name for k, r in resolved.items()}
            claims, uncoded = _contested_claims(gameweek, resolved, names)
            contested.extend(claims)
            unresolved_claims += uncoded
            for row in resolved.values():
                if _has_squad(row):
                    uncoded_holdings += _fold_spells(
                        row, gameweek, observed, open_spells, closed_spells, latest_player,
                    )

    last_populated = populated[-1] if populated else None
    # Gameweeks a manager's absence is theirs to explain: every gameweek that
    # recorded somebody. One that recorded nobody, or was never captured or
    # read, is stated once for the whole league instead.
    measurable = set(populated) - set(unreached)
    managers = [
        _finish_manager(acc, measurable, through_gameweek, last_populated)
        for acc in accumulators.values()
    ]
    managers.sort(key=_manager_order)
    # Everything names a manager as they are called now, so a rename never
    # shows one person under two names.
    names = {m.manager_key: m.manager_name for m in managers}
    contested = [
        dataclasses.replace(
            claim,
            winner_manager_name=(
                names.get(claim.winner_manager_key, claim.winner_manager_name)
                if claim.winner_manager_key is not None else None
            ),
            losers=[
                dataclasses.replace(loser, manager_name=names.get(loser.manager_key, loser.manager_name))
                for loser in claim.losers
            ],
        )
        for claim in contested
    ]

    swaps: LeagueSwaps | None = None
    classic_swaps = not is_draft and (
        classic_transfers is not None or transfers_unavailable is not None
    )
    if classic_swaps and managers:
        if classic_transfers is None:
            swap_ledger.transfers_unavailable = transfers_unavailable
        else:
            for key in sorted(names):
                read = classic_transfers.get(key)
                if read is None:
                    swap_ledger.transfers_missing.append(key)
                    continue
                swap_ledger.add_classic_moves(
                    key, read, start_gameweek=start_gameweek, through_gameweek=through_gameweek,
                )
        swaps = build_swaps(
            swap_ledger, swap_points,
            through_gameweek=through_gameweek, start_gameweek=start_gameweek, names=names,
        )
        managers = [
            dataclasses.replace(m, swaps=swaps.by_manager.get(m.manager_key)) for m in managers
        ]
    if is_draft and managers:
        drafts = held_draft_gameweeks(store.season, store.league_id)
        swaps = build_swaps(
            swap_ledger, swap_points,
            through_gameweek=through_gameweek, start_gameweek=start_gameweek, names=names,
            redrafts=drafts.gameweeks, unplaced_drafts=drafts.unplaced,
            drafts_recorded=drafts.recorded > 0,
        )
        managers = [
            dataclasses.replace(m, swaps=swaps.by_manager.get(m.manager_key)) for m in managers
        ]

    draft: DraftMeasures | None = None
    if is_draft and managers and swaps is not None and (
        draft_elements is not None or draft_elements_unavailable
    ):
        draft = build_draft_measures(
            swap_ledger, swap_points, swaps.coverage.usable,
            recorded_drafts(store.season, store.league_id), draft_elements,
            start_gameweek=start_gameweek, through_gameweek=through_gameweek, names=names,
            listed=listed_drafts, listing_unavailable=listed_drafts_unavailable,
        )
        managers = [
            dataclasses.replace(m, draft_hold=draft.by_manager.get(m.manager_key))
            for m in managers
        ]

    ownership: list[PlayerOwnership] | None = None
    if is_draft:
        for spell_key, spell in open_spells.items():
            closed_spells.setdefault(spell_key[0], []).append(spell)
        ownership = []
        for code, spells in closed_spells.items():
            player = latest_player[code]
            ownership.append(PlayerOwnership(
                code=code,
                name=player.name,
                position=player.position,
                spells=[
                    OwnershipSpell(
                        manager_key=s.manager_key,
                        manager_name=names.get(s.manager_key, ""),
                        first_gameweek=s.first,
                        last_gameweek=s.last,
                        gameweeks_observed=s.observed,
                    )
                    for s in sorted(spells, key=lambda s: (s.first, s.manager_key))
                ],
            ))
        ownership.sort(key=lambda p: (-len(p.spells), p.name, p.code))

    gaps = SeasonGaps(
        uncaptured=uncaptured,
        unreadable=unreadable,
        unreached=unreached,
        coarse=coarse,
        claims_unrecorded=claims_unrecorded,
    )
    if managers:
        qualifiers = _qualifiers(
            gaps, managers, start_gameweek,
            unresolved_claims=unresolved_claims, uncoded_holdings=uncoded_holdings,
            is_draft=is_draft,
        ) + (_swap_qualifiers(swaps) if swaps is not None else []) + (
            _draft_qualifiers(draft) if draft is not None else []
        )
    else:
        qualifiers = [
            f"No league history has been recorded through GW{through_gameweek}, so there is "
            f"nothing to measure.",
        ]

    return LeagueSeason(
        season=store.season,
        fpl_format=store.fpl_format,
        league_id=store.league_id,
        start_gameweek=start_gameweek,
        through_gameweek=through_gameweek,
        managers=managers,
        gaps=gaps,
        ownership=ownership,
        contested_claims=contested if is_draft else None,
        qualifiers=qualifiers,
        swaps=swaps,
        draft=draft,
    )


def _draft_qualifiers(draft: DraftMeasures) -> list[str]:
    lines: list[str] = []
    if not draft.drafts_recorded:
        lines.append(
            "No draft is recorded for this league, so nothing can be measured against it: "
            "'fpl league-recap --draft' saves each draft's picks while FPL still serves them.",
        )
    for w in draft.windows:
        if w.problem is None:
            continue
        span = (
            f" (GW{w.first_gameweek}-GW{w.last_gameweek})" if w.first_gameweek is not None else ""
        )
        lines.append(f"The draft{span} isn't measured: {w.problem}.")
    if draft.without_gameweek and any(w.problem is None for w in draft.windows):
        lines.append(
            "A draft with no recorded gameweek can't end the one before it, so that one is "
            "measured as if it ran to the latest gameweek, across any redraft the record hides.",
        )
    if draft.listing_unavailable and any(w.problem is None for w in draft.windows):
        lines.append(
            "FPL's list of this league's drafts could not be read, so a redraft nobody saved "
            "can't be ruled out: a draft measured here may run across one.",
        )
    for w in draft.windows:
        if w.unplaced_picks:
            lines.append(
                f"{w.unplaced_picks} pick(s) in the draft from GW{w.first_gameweek} name a player "
                f"or manager that can't be placed; a manager missing one has no draft-and-hold "
                f"for that draft.",
            )
    if draft.missing_rows:
        lines.append(
            f"{draft.missing_rows} drafted or held player-gameweek(s) had no row in the points "
            f"file, so the player wasn't in FPL's list that week, and count as 0.",
        )
    if any(w.problem is None for w in draft.windows):
        lines.append(DRAFT_HINDSIGHT_NOTE)
    return lines


def _finish_manager(
    acc: _Manager, measurable: set[int], through_gameweek: int, last_populated: int | None,
) -> ManagerSeason:
    scored = sorted(acc.scores)
    values = [acc.scores[gw] for gw in scored]
    best = max(scored, key=lambda gw: (acc.scores[gw], -gw), default=None)
    worst = min(scored, key=lambda gw: (acc.scores[gw], gw), default=None)

    # Still in the league means their span runs to the end of the window, so a
    # trailing gap is theirs too; a manager who left is measured to their last row.
    first, last = acc.first_recorded, acc.last_recorded
    end = through_gameweek if last is not None and last == last_populated else last
    span = set(range(first, end + 1)) if first is not None and end is not None else set()
    # Their own unknown row, or a gameweek that recorded others and not them
    # (the recap records only the first standings page of a large league).
    unmeasured = sorted((span & measurable) - set(scored))

    bench_gws = sorted(acc.bench)
    bench_worst = max(bench_gws, key=lambda gw: (acc.bench[gw], -gw), default=None)

    return ManagerSeason(
        manager_key=acc.manager_key,
        manager_name=acc.manager_name,
        first_recorded_gameweek=first,
        last_recorded_gameweek=last,
        unmeasured_gameweeks=unmeasured,
        scores=ScoreSpread(
            gameweeks=scored,
            mean=round(statistics.fmean(values), 1) if values else None,
            best=GameweekScore(best, acc.scores[best]) if best is not None else None,
            worst=GameweekScore(worst, acc.scores[worst]) if worst is not None else None,
            stdev=round(statistics.pstdev(values), 1) if len(values) > 1 else None,
        ),
        all_play=AllPlayRecord(
            gameweeks=scored, wins=acc.wins, draws=acc.draws, losses=acc.losses,
        ),
        bench=BenchLosses(
            gameweeks=bench_gws,
            points=sum(acc.bench.values()) if bench_gws else None,
            worst=(
                GameweekScore(bench_worst, acc.bench[bench_worst])
                if bench_worst is not None and acc.bench[bench_worst] > 0 else None
            ),
        ),
        keeper=KeeperChoice(
            gameweeks=acc.keeper_gameweeks,
            started_points=acc.keeper_started,
            benched_points=acc.keeper_benched,
            benched_outscored=acc.keeper_outscored,
            bench_keeper_came_on=acc.keeper_came_on,
        ),
        players=PlayersUsed(
            gameweeks=acc.points_gameweeks,
            squad_gameweeks=acc.squad_gameweeks,
            free_hit_gameweeks=acc.free_hit_gameweeks,
            used=len(acc.codes_used) if acc.squad_gameweeks else None,
            unresolved=acc.unresolved,
            starts=acc.starts,
            low_return_starts=acc.low_return_starts,
            no_fixture_starts=acc.no_fixture_starts,
        ),
    )


def _manager_order(manager: ManagerSeason) -> tuple[float, float, int]:
    """All-play win share first, then mean score, then the key.

    Ordered on the measures themselves, never on arrival order, so a tie
    always lands the same way whatever order the standings endpoint served.
    """
    share = manager.all_play.win_share
    mean = manager.scores.mean
    return (-(share if share is not None else -1.0), -(mean if mean is not None else -1.0),
            manager.manager_key)


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------


def _score(entry: GameweekScore | None) -> dict[str, int] | None:
    return None if entry is None else {"gameweek": entry.gameweek, "points": entry.points}


def serialize_manager_season(manager: ManagerSeason) -> dict[str, object]:
    scores, all_play, bench = manager.scores, manager.all_play, manager.bench
    keeper, players = manager.keeper, manager.players
    return {
        "manager_key": manager.manager_key,
        "manager_name": manager.manager_name,
        "first_recorded_gameweek": manager.first_recorded_gameweek,
        "last_recorded_gameweek": manager.last_recorded_gameweek,
        "unmeasured_gameweeks": manager.unmeasured_gameweeks,
        "scores": {
            "gameweeks": scores.gameweeks,
            "mean": scores.mean,
            "best": _score(scores.best),
            "worst": _score(scores.worst),
            "stdev": scores.stdev,
        },
        "all_play": {
            "gameweeks": all_play.gameweeks,
            "wins": all_play.wins,
            "draws": all_play.draws,
            "losses": all_play.losses,
            "win_share": round(all_play.win_share, 3) if all_play.win_share is not None else None,
        },
        "bench": {
            "gameweeks": bench.gameweeks,
            "points": bench.points,
            "worst": _score(bench.worst),
            "hindsight": True,
        },
        "keeper": {
            "gameweeks": keeper.gameweeks,
            "hindsight": True,
            "started_points": keeper.started_points,
            "benched_points": keeper.benched_points,
            "benched_outscored": keeper.benched_outscored,
            "bench_keeper_came_on": keeper.bench_keeper_came_on,
        },
        "swaps": None if manager.swaps is None else serialize_manager_swaps(manager.swaps),
        "draft_hold": (
            None if manager.draft_hold is None else serialize_draft_hold(manager.draft_hold)
        ),
        "players": {
            "gameweeks": players.gameweeks,
            "squad_gameweeks": players.squad_gameweeks,
            "free_hit_gameweeks": players.free_hit_gameweeks,
            "used": players.used,
            "unresolved": players.unresolved,
            "starts": players.starts,
            "low_return_starts": players.low_return_starts,
            "no_fixture_starts": players.no_fixture_starts,
        },
    }


def serialize_ownership(player: PlayerOwnership) -> dict[str, object]:
    return {
        "code": player.code,
        "name": player.name,
        "position": player.position,
        "spells": [
            {
                "manager_key": s.manager_key,
                "manager_name": s.manager_name,
                "first_gameweek": s.first_gameweek,
                "last_gameweek": s.last_gameweek,
                "gameweeks_observed": s.gameweeks_observed,
            }
            for s in player.spells
        ],
    }


def serialize_contested_claim(claim: ContestedClaim) -> dict[str, object]:
    return {
        "gameweek": claim.gameweek,
        "code": claim.code,
        "name": claim.name,
        "team": claim.team,
        "claimants": claim.claimants,
        "winner_manager_key": claim.winner_manager_key,
        "winner_manager_name": claim.winner_manager_name,
        "losers": [
            {"manager_key": c.manager_key, "manager_name": c.manager_name, "priority": c.priority}
            for c in claim.losers
        ],
    }
