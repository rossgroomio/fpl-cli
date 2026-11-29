"""The best legal XI a manager could have fielded from a recorded 15.

A public home for the reselection behind the league recap's Biggest Bench
award and its `best_xi_gain`, so a season-to-date measure (issue #566), or a
script outside the package, reads points left on the bench the same way the
recap does without importing a private CLI module.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fpl_cli.services.scoring.constants import VALID_FORMATIONS

if TYPE_CHECKING:
    from fpl_cli.cli._league_recap_types import RecapManagerPlayer

__all__ = ["BestXISelection", "best_xi_selection"]


@dataclass(frozen=True)
class BestXISelection:
    """The best legal XI from a recorded 15, set against the XI that counted.

    `gain` is how many more points it would have scored -- what the Biggest
    Bench award ranks on. `benched` are the players it brings in off the
    bench and `dropped` the ones it leaves out of the XI that counted: the
    two halves of one swap, each highest scorer first. Both are empty, and
    the gain 0, when no legal XI beats the one that played -- or when the
    recorded squad cannot field one at all (a pick the bootstrap could not
    resolve leaves it a player short).
    """

    gain: int
    benched: tuple[RecapManagerPlayer, ...]
    dropped: tuple[RecapManagerPlayer, ...]


_NO_BETTER_XI = BestXISelection(gain=0, benched=(), dropped=())


def best_xi_selection(
    squad: Sequence[RecapManagerPlayer],
    *,
    captain_played: bool,
) -> BestXISelection:
    """Reselect the best legal XI from a manager's 15 on the points they scored.

    The bench's raw sum overstates what the bench cost every time (issue
    #350): only one goalkeeper plays, so a bench keeper's points are worth
    the difference against the one who did and nothing when he scored less;
    and an outfielder can only come in for someone one of the eight legal
    formations lets him replace. For each formation this takes the top
    scorers by position and keeps the best total. Its gain over the XI that
    counted -- the players who `contributed`, auto-subs applied -- is exactly
    the points left on the bench, and nothing else is.

    The player whose points were doubled stays in the XI: the captain when
    he played, the vice-captain when he did not (and only where the vice
    counted himself -- a vice auto-subbed out doubled nobody). Left free,
    the reselection would quietly move the armband and count a multiplier
    nobody could have had. Draft has no captain, so nothing is held.

    Ties go the way of the XI that played: a bench player level with a
    starter is never named as wrongly benched, a formation that only matches
    the actual total is not a better one, and of two formations level on the
    best total the one that changes fewer players is the one named -- so
    nobody is named as benched for a swap that gained nothing. Bench Boost
    has all 15 counting, so the gain is 0 by construction.

    Two players are no pick at all. A starter auto-subbed out had no
    minutes, so his zero could never have scored in any XI; left in the
    pool he would be picked over a team-mate on a red card and printed as
    "benched" when he started. And a draft player the main game could not
    be matched to carries a false zero, not a score (`unmatched`), so a
    squad holding one has no best XI to reselect: every bench player would
    "beat" him and the gain would be points the manager never left behind.
    """
    if any(p["unmatched"] for p in squad):
        return _NO_BETTER_XI

    contributed = [p for p in squad if p["contributed"]]
    actual_points = sum(p["points"] for p in contributed)

    role = "is_captain" if captain_played else "is_vice_captain"
    held = next((p for p in contributed if p[role]), None)

    by_position: dict[str, list[RecapManagerPlayer]] = {"GK": [], "DEF": [], "MID": [], "FWD": []}
    for p in squad:
        if p["position"] in by_position and not p["auto_sub_out"]:
            by_position[p["position"]].append(p)
    # Highest scorer first, a starter ahead of a bench player on level points
    # so the reselection never swaps for nothing.
    for ranked in by_position.values():
        ranked.sort(key=lambda p: (-p["points"], not p["contributed"]))

    def _line(position: str, count: int) -> list[RecapManagerPlayer] | None:
        ranked = by_position[position]
        if len(ranked) < count:
            return None
        top = ranked[:count]
        if held is None or held["position"] != position or any(p is held for p in top):
            return top
        return [held, *[p for p in ranked if p is not held][: count - 1]]

    def _formation_xi(def_n: int, mid_n: int, fwd_n: int) -> list[RecapManagerPlayer] | None:
        xi: list[RecapManagerPlayer] = []
        for position, count in (("GK", 1), ("DEF", def_n), ("MID", mid_n), ("FWD", fwd_n)):
            line = _line(position, count)
            if line is None:
                return None
            xi.extend(line)
        return xi

    best_points = actual_points
    best_xi: list[RecapManagerPlayer] | None = None
    best_swaps = 0
    for def_n, mid_n, fwd_n in VALID_FORMATIONS:
        xi = _formation_xi(def_n, mid_n, fwd_n)
        if xi is None:
            continue
        total = sum(p["points"] for p in xi)
        swaps = sum(1 for p in xi if not p["contributed"])
        if total > best_points or (total == best_points and best_xi is not None and swaps < best_swaps):
            best_points, best_xi, best_swaps = total, xi, swaps
    if best_xi is None:
        return _NO_BETTER_XI

    by_points = functools.partial(sorted, key=lambda p: -p["points"])
    return BestXISelection(
        gain=best_points - actual_points,
        benched=tuple(by_points(p for p in best_xi if not p["contributed"])),
        dropped=tuple(by_points(p for p in contributed if not any(p is q for q in best_xi))),
    )
