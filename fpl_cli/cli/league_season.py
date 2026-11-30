"""Season-to-date league measures read back from the league-history ledger."""
# Pattern: direct-api (reads the local ledger; for swap value it also fetches every
# player's gameweek points from FPL-Core-Insights, and a classic league each
# manager's transfer history from FPL)

from __future__ import annotations

import asyncio
import csv
import logging
from contextlib import nullcontext
from typing import TYPE_CHECKING

import click
import httpx
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table

from fpl_cli.cli._context import (
    Format,
    console,
    error_console,
    fpl_config,
    get_format,
    get_settings,
)
from fpl_cli.cli._json import (
    config_failure_boundary,
    emit_failure,
    emit_json,
    json_output_mode,
    output_format_option,
)
from fpl_cli.season import is_season_label, season_label
from fpl_cli.utils.gameweek import format_gameweek_list

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from fpl_cli.services.league_season import LeagueSeason
    from fpl_cli.services.league_season_classic_moves import ClassicTransferRead
    from fpl_cli.services.league_season_draft import DraftElement, ListedDraft
    from fpl_cli.services.league_season_swaps import SwapMove

logger = logging.getLogger(__name__)

# How many players the ownership table shows: the most-traded first. The JSON
# carries every player.
_OWNERSHIP_ROWS = 10


@click.command("league-season")
@click.option("--gameweek", "-g", type=click.IntRange(min=1),
              help="Measure through this gameweek (default: the latest recorded)")
@click.option("--season", "season_override", type=str,
              help="Season to measure, e.g. 2025-26 (default: the current season)")
@click.option("--draft", "is_draft", is_flag=True, default=False,
              help="Use draft league (only needed when both formats are configured)")
@output_format_option
@click.pass_context
@config_failure_boundary
def league_season_command(
    ctx: click.Context,
    gameweek: int | None,
    season_override: str | None,
    is_draft: bool,
    output_format: str,
) -> None:
    """Show how the season has gone for each manager in your league.

    Score spread, an all-play record (every manager against every other,
    every gameweek), points left on the bench, keeper choice, players used
    and starters who returned a point or fewer, and what each transfer or
    waiver move gained or cost. Draft leagues also get who held each player
    and which waiver claims were contested.

    Reads what `league-recap` has recorded each gameweek. The move measures
    also fetch every player's gameweek points (and, for classic, each
    manager's transfer history) and are left out if that fails. Gameweeks
    that could not be measured are named beneath the tables, never counted
    as zero.
    """
    from fpl_cli.services.league_history import LeagueHistoryStore, most_recent_captured_season
    from fpl_cli.services.league_season import (
        HINDSIGHT_MEASURES,
        build_league_season,
        serialize_contested_claim,
        serialize_manager_season,
        serialize_ownership,
    )
    from fpl_cli.services.league_season_classic_moves import classic_entry_ids
    from fpl_cli.services.league_season_draft import serialize_draft_window
    from fpl_cli.services.league_season_swaps import serialize_swap_move

    settings = get_settings(ctx)
    fmt = get_format(ctx)
    if fmt == Format.DRAFT:
        is_draft = True
    elif fmt == Format.CLASSIC:
        is_draft = False
    fpl_format = "draft" if is_draft else "classic"

    with json_output_mode() if output_format == "json" else nullcontext() as stdout:
        if season_override and not is_season_label(season_override):
            emit_failure(
                "league-season",
                f"'{season_override}' is not a season label. Use the ledger's own form, "
                f"e.g. {season_label()}.",
                output_format,
            )

        key = "draft_league_id" if is_draft else "classic_league_id"
        league_id = fpl_config(settings).get(key)
        if not league_id:
            emit_failure(
                "league-season",
                f"No {fpl_format} league id is configured, so there is no ledger partition "
                f"to read. Set fpl.{key} in settings.yaml (or run 'fpl init').",
                output_format,
            )

        # The season the ledger was last written under, as `league-fines`
        # reads it, so a season overrunning the July cutover is not read from
        # an empty partition beside the full one.
        season = (
            season_override
            or most_recent_captured_season(fpl_format, league_id)
            or season_label()
        )

        store = LeagueHistoryStore(season, fpl_format, league_id)
        captured = store.captured_gameweeks()
        # Never past the latest recorded gameweek: a window running beyond it
        # would only name gameweeks that have not happened as never captured.
        latest = captured[-1] if captured else 0
        through = latest if gameweek is None else (min(gameweek, latest) if captured else gameweek)

        # Only the gameweeks the ledger recorded: a gameweek it never captured
        # has no recorded squad to check a points file against.
        swap_gameweeks = [gw for gw in captured if gw <= through]
        swap_points = (
            asyncio.run(_fetch_swap_points(season, swap_gameweeks)) if swap_gameweeks else None
        )
        classic_transfers = None
        transfers_unavailable = None
        if not is_draft and swap_gameweeks:
            if season != season_label():
                transfers_unavailable = (
                    f"FPL serves transfer history only for the season in progress, so {season}'s "
                    f"classic swap measures can't be taken."
                )
            else:
                entries = classic_entry_ids(store, through)
                classic_transfers = asyncio.run(_fetch_classic_transfers(entries))
                if classic_transfers is None:
                    transfers_unavailable = (
                        "FPL's transfer history could not be fetched, so the classic swap "
                        "measures are left out rather than scored as zero."
                    )
        draft_elements = (
            asyncio.run(_fetch_draft_elements()) if is_draft and swap_gameweeks else None
        )
        listed_drafts = (
            asyncio.run(_fetch_listed_drafts(league_id)) if is_draft and swap_gameweeks else None
        )
        result = build_league_season(
            store, through, swap_points=swap_points,
            classic_transfers=classic_transfers, transfers_unavailable=transfers_unavailable,
            draft_elements=draft_elements,
            draft_elements_unavailable=is_draft and bool(swap_gameweeks) and draft_elements is None,
            listed_drafts=listed_drafts,
            listed_drafts_unavailable=is_draft and bool(swap_gameweeks) and listed_drafts is None,
        )

        if output_format == "json":
            gaps = result.gaps
            emit_json(
                "league-season",
                {
                    "managers": [serialize_manager_season(m) for m in result.managers],
                    "ownership": (
                        None if result.ownership is None
                        else [serialize_ownership(p) for p in result.ownership]
                    ),
                    "contested_claims": (
                        None if result.contested_claims is None
                        else [serialize_contested_claim(c) for c in result.contested_claims]
                    ),
                    "swaps": (
                        None if result.swaps is None
                        else [serialize_swap_move(m) for m in result.swaps.moves]
                    ),
                    "drafts": (
                        None if result.draft is None
                        else [serialize_draft_window(w) for w in result.draft.windows]
                    ),
                },
                metadata={
                    "season": result.season,
                    "fpl_format": result.fpl_format,
                    "league_id": result.league_id,
                    "gameweek": result.through_gameweek,
                    "start_gameweek": result.start_gameweek,
                    "manager_count": len(result.managers),
                    "score_basis": "net of transfer hits",
                    "hindsight_measures": list(HINDSIGHT_MEASURES),
                    "gaps": {
                        "uncaptured": gaps.uncaptured,
                        "unreadable": gaps.unreadable,
                        "unreached": gaps.unreached,
                        "coarse": gaps.coarse,
                        "claims_unrecorded": gaps.claims_unrecorded,
                    },
                    "swap_points": _swap_points_metadata(result),
                    "qualifiers": result.qualifiers,
                },
                file=stdout,
            )
            return

        _render(result)


async def _fetch_swap_points(
    season: str, gameweeks: Iterable[int],
) -> dict[int, dict[int, int]] | None:
    """Every player's points for the given gameweeks, or None when the dataset can't be reached.

    The caller passes only gameweeks the ledger has recorded, and the recap
    records only finished gameweeks, so nothing in progress is read. Degrades
    to None rather than failing the command: the other measures need no network.
    """
    from fpl_cli.api.core_insights import CoreInsightsClient, make_core_insights_fetcher

    try:
        async with CoreInsightsClient(make_core_insights_fetcher(), seasons=(season,)) as client:
            return await client.get_gameweek_points(gameweeks)
    except (httpx.HTTPError, OSError, ValueError, csv.Error) as exc:
        # Network, an unwritable cache directory or a malformed file (bad
        # encoding is a ValueError, bad rows a csv.Error): the ledger measures
        # still stand, so this degrades rather than fails (#170).
        logger.warning("Could not fetch player points for swap value: %s", exc)
        return None


async def _fetch_draft_elements() -> dict[int, DraftElement] | None:
    """The draft game's players, by its own element id, as the main game knows them.

    The saved draft picks name draft element ids, which the draft game numbers
    on its own, so each is read through the player's `code`. None when the
    player list can't be had, which leaves the measures against the draft out.
    """
    from fpl_cli.api.fpl_draft import FPLDraftClient
    from fpl_cli.models.player import POSITION_MAP, usable_code
    from fpl_cli.services.league_season_draft import DraftElement

    try:
        async with FPLDraftClient() as client:
            bootstrap = await client.get_bootstrap_static()
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.warning("Could not fetch the draft player list: %s", exc)
        return None
    teams = {
        t.get("id"): t.get("short_name") for t in bootstrap.get("teams") or []
        if isinstance(t, dict)
    }
    elements: dict[int, DraftElement] = {}
    for e in bootstrap.get("elements") or []:
        if not isinstance(e, dict):
            continue
        element_id, code = e.get("id"), usable_code(e.get("code"))
        element_type = e.get("element_type")
        position = POSITION_MAP.get(element_type) if isinstance(element_type, int) else None
        if not isinstance(element_id, int) or code is None or position is None:
            continue
        elements[element_id] = DraftElement(
            code=code, name=str(e.get("web_name") or ""),
            team=str(teams.get(e.get("team")) or "???"), position=position,
        )
    return elements or None


async def _fetch_listed_drafts(league_id: int) -> list[ListedDraft] | None:
    """The drafts the league details say were held, with the gameweek each came into force.

    The saved snapshots only know the drafts `league-recap --draft` got to; FPL
    lists every held one, so a redraft nobody recorded still ends the draft
    before it. None when the details can't be had, which leaves the measures
    to the snapshots alone.
    """
    from fpl_cli.api.fpl_draft import FPLDraftClient
    from fpl_cli.services.league_history_drafts import api_id, completed_drafts
    from fpl_cli.services.league_season_draft import ListedDraft

    try:
        async with FPLDraftClient() as client:
            details = await client.get_league_details(league_id)
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.warning("Could not fetch the draft league's details: %s", exc)
        return None
    league = details.get("league") if isinstance(details, dict) else None
    found = league.get("drafts") if isinstance(league, dict) else None
    if not isinstance(found, list):
        return None
    listed: list[ListedDraft] = []
    for entry in completed_drafts(found):
        draft_id = api_id(entry["id"])
        if draft_id is not None:
            listed.append(ListedDraft(draft_id, api_id(entry.get("event"))))
    return listed


# Transfer histories read at once.
_TRANSFERS_CONCURRENCY = 5


async def _fetch_classic_transfers(
    entries: Mapping[int, int],
) -> dict[int, ClassicTransferRead] | None:
    """Each classic manager's transfer history, keyed by manager key.

    None when the season's player list can't be had, since no transfer can be
    read without it. A manager whose own history fails is left out of the
    result, which the measures name, rather than failing the league.
    """
    from fpl_cli.api.fpl import FPLClient
    from fpl_cli.models.player import usable_code
    from fpl_cli.services.league_season_classic_moves import (
        ClassicPlayer,
        read_classic_transfers,
    )

    try:
        async with FPLClient() as client:
            players = await client.get_players()
            teams = {t.id: t.short_name for t in await client.get_teams()}
            lookup: dict[int, ClassicPlayer] = {}
            for p in players:
                code = usable_code(p.code)
                if code is not None:
                    lookup[p.id] = ClassicPlayer(
                        code=code, name=p.web_name, team=teams.get(p.team_id, "???"),
                        position=p.position_name,
                    )
            gate = asyncio.Semaphore(_TRANSFERS_CONCURRENCY)

            async def _one(key: int, entry_id: int) -> tuple[int, ClassicTransferRead | None]:
                async with gate:
                    try:
                        rows = await client.get_manager_transfers(entry_id)
                        # An error body is a dict and a missing one is None: both are a
                        # failed fetch, not a manager with no transfers.
                        if not isinstance(rows, list):
                            raise ValueError(f"expected a list, got {type(rows).__name__}")
                        return key, read_classic_transfers(rows, lookup)
                    except (httpx.HTTPError, OSError, ValueError) as exc:
                        logger.warning("Could not read transfers for entry %s: %s", entry_id, exc)
                        return key, None

            results = await asyncio.gather(*(_one(k, e) for k, e in sorted(entries.items())))
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.warning("Could not fetch the player list for classic swap value: %s", exc)
        return None
    return {key: read for key, read in results if read is not None}


def _swap_points_metadata(result: LeagueSeason) -> dict[str, object] | None:
    if result.swaps is None:
        return None
    from fpl_cli.services.league_season_swaps import POINTS_SOURCE

    coverage = result.swaps.coverage
    return {
        "source": POINTS_SOURCE,
        "reachable": not coverage.unreachable,
        "gameweeks": coverage.usable,
        "unpublished": coverage.unpublished,
        "unverified": coverage.unverified,
        "disagreeing": [
            {"gameweek": gw, "players": count} for gw, count in sorted(coverage.disagreeing.items())
        ],
        "uncoded_moves": coverage.uncoded_moves,
        "closed_loops": coverage.closed_loops,
        "redrafts": result.swaps.redrafts,
        "unplaced_drafts": result.swaps.unplaced_drafts,
        "drafts_recorded": result.swaps.drafts_recorded,
        "unreconciled": [
            {"manager_key": key, "gameweek": gw} for key, gw in coverage.unreconciled
        ],
        "unchecked": [
            {"manager_key": key, "gameweek": gw} for key, gw in coverage.unchecked
        ],
        "transfers_missing": coverage.transfers_missing,
        "transfers_unavailable": coverage.transfers_unavailable,
        "unplaced_transfers": coverage.unplaced_transfers,
    }


def _render(result: LeagueSeason) -> None:
    from fpl_cli.services.league_season import DRAFT_HINDSIGHT_NOTE

    console.print(Panel.fit(
        f"[bold blue]League Season - {result.season} ({result.fpl_format})[/bold blue]",
    ))

    if not result.has_records:
        error_console.print(
            "[yellow]No league history is recorded for this season yet.[/yellow]\n"
            "[dim]History is recorded as 'fpl league-recap' runs.[/dim]",
        )
        return

    error_console.print(
        f"[dim]GW{result.start_gameweek}-GW{result.through_gameweek} "
        f"- {len(result.managers)} managers, scores net of hits[/dim]\n",
    )

    scores = Table(title="Scores", show_header=True, header_style="bold")
    scores.add_column("Manager")
    scores.add_column("GWs", justify="right")
    scores.add_column("Mean", justify="right")
    scores.add_column("Best", justify="right")
    scores.add_column("Worst", justify="right")
    scores.add_column("SD", justify="right")
    scores.add_column("All-play W-D-L", justify="right")
    scores.add_column("Win %", justify="right")
    for m in result.managers:
        s, a = m.scores, m.all_play
        scores.add_row(
            rich_escape(m.manager_name),
            str(len(s.gameweeks)),
            _num(s.mean),
            f"{s.best.points} (GW{s.best.gameweek})" if s.best else "-",
            f"{s.worst.points} (GW{s.worst.gameweek})" if s.worst else "-",
            _num(s.stdev),
            f"{a.wins}-{a.draws}-{a.losses}",
            "-" if a.win_share is None else f"{a.win_share:.0%}",
        )
    console.print(scores)

    squads = Table(title="Squads", show_header=True, header_style="bold")
    squads.add_column("Manager")
    squads.add_column("Left on bench*", justify="right")
    squads.add_column("GK started/benched", justify="right")
    squads.add_column("Benched GK better*", justify="right")
    squads.add_column("Players used", justify="right")
    squads.add_column("Starts <=1pt", justify="right")
    for m in result.managers:
        k, p = m.keeper, m.players
        squads.add_row(
            rich_escape(m.manager_name),
            "-" if m.bench.points is None else f"{m.bench.points} ({len(m.bench.gameweeks)} GWs)",
            f"{k.started_points}/{k.benched_points}" if k.gameweeks else "-",
            f"{k.benched_outscored} of {len(k.gameweeks)}" if k.gameweeks else "-",
            "-" if p.used is None else str(p.used),
            f"{p.low_return_starts} of {p.starts}" if p.starts else "-",
        )
    console.print(squads)
    # Draft has no armband, so only classic says where it stayed.
    armband = ", armband left where it was," if result.fpl_format == "classic" else ""
    console.print(
        f"[dim]* hindsight: the best valid eleven from the squad held{armband} and whether "
        "the benched keeper went on to outscore the one started[/dim]",
    )

    if result.ownership:
        traded = [p for p in result.ownership if len(p.spells) > 1][:_OWNERSHIP_ROWS]
        if traded:
            table = Table(title="Most-traded players", show_header=True, header_style="bold")
            table.add_column("Player")
            table.add_column("Spells", justify="right")
            table.add_column("Held by")
            for player in traded:
                table.add_row(
                    rich_escape(player.name),
                    str(len(player.spells)),
                    rich_escape(", ".join(
                        f"{s.manager_name} GW{s.first_gameweek}"
                        + (f"-{s.last_gameweek}" if s.last_gameweek != s.first_gameweek else "")
                        for s in player.spells
                    )),
                )
            console.print(table)

    if result.contested_claims:
        table = Table(title="Contested claims", show_header=True, header_style="bold")
        table.add_column("GW", justify="right")
        table.add_column("Player")
        table.add_column("Won by")
        table.add_column("Lost by")
        for claim in result.contested_claims:
            table.add_row(
                str(claim.gameweek),
                rich_escape(f"{claim.name} ({claim.team})"),
                rich_escape(claim.winner_manager_name or "not recorded"),
                rich_escape(", ".join(c.manager_name for c in claim.losers)),
            )
        console.print(table)

    if result.swaps is not None and (
        result.swaps.moves
        or any(m.swaps is not None and (m.swaps.set_aside or m.swaps.hits) for m in result.managers)
    ):
        _render_swaps(result)

    draft_legend = result.draft is not None and any(
        w.problem is None for w in result.draft.windows
    )
    if draft_legend:
        _render_draft(result)

    error_console.print()
    for line in result.qualifiers:
        # The draft-and-hold legend is already under its table.
        if draft_legend and line == DRAFT_HINDSIGHT_NOTE:
            continue
        error_console.print(f"[dim]{rich_escape(line)}[/dim]")


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def _move_label(move: SwapMove) -> str:
    signed = "?" if move.value is None else f"{move.value:+d}"
    sides = (
        f": {move.in_points} v {move.out_points}"
        if move.in_points is not None and move.out_points is not None else ""
    )
    wildcard = " (WC)" if move.wildcard else ""
    return (
        f"{move.player_in.name} for {move.player_out.name} GW{move.gameweek} "
        f"({signed}{sides}){wildcard}"
    )


def _render_draft(result: LeagueSeason) -> None:
    draft = result.draft
    if draft is None:
        return
    hold = Table(title="Draft and hold*", show_header=True, header_style="bold")
    hold.add_column("Manager")
    hold.add_column("GWs", justify="right")
    hold.add_column("Drafted XI", justify="right")
    hold.add_column("Held XI", justify="right")
    hold.add_column("Difference", justify="right")
    for m in result.managers:
        h = m.draft_hold
        if h is None:
            continue
        hold.add_row(
            rich_escape(m.manager_name),
            str(len(h.gameweeks)),
            "-" if h.drafted_points is None else str(h.drafted_points),
            "-" if h.held_points is None else str(h.held_points),
            "-" if h.difference is None else f"{h.difference:+d}",
        )
    console.print(hold)
    console.print(
        "[dim]* hindsight: the best valid eleven each gameweek from the fifteen drafted, "
        "against the same from the squad held; positive means the squad built since did "
        "better; a redraft starts a fresh baseline[/dim]",
    )

    for w in draft.windows:
        if w.problem is not None:
            continue
        span = f"GW{w.first_gameweek}-GW{w.last_gameweek}"
        # Say which gameweeks the figures leave out, so a window with a week
        # set aside doesn't read as a full one.
        left_out = f"; {format_gameweek_list(w.skipped)} left out" if w.skipped else ""
        rounds = Table(title=f"Points by draft round ({span}{left_out})", show_header=True,
                       header_style="bold")
        rounds.add_column("Round", justify="right")
        rounds.add_column("Points (total)", justify="right")
        rounds.add_column("Points (drafter held)", justify="right")
        rounds.add_column("Best pick")
        for r in w.rounds:
            best = r.best
            rounds.add_row(
                str(r.round),
                str(r.points),
                "-" if r.held_points is None else str(r.held_points),
                "-" if best is None else rich_escape(
                    f"{best.name} ({best.manager_name}) {best.points}"
                    + ("" if best.held_points is None else f" ({best.held_points} held)"),
                ),
            )
        console.print(rounds)
        if w.undrafted_xi:
            players = ", ".join(f"{p.name} {p.points}" for p in w.undrafted_xi)
            console.print(rich_escape(
                f"Best eleven from players not drafted on draft day ({span}): "
                f"{w.undrafted_points} points - {players}",
            ))


def _render_swaps(result: LeagueSeason) -> None:
    classic = result.fpl_format == "classic"
    title = "Transfers" if classic else "Waiver and free-agent moves"
    table = Table(title=title, show_header=True, header_style="bold")
    table.add_column("Manager")
    table.add_column("Moves", justify="right")
    table.add_column("Gain", justify="right")
    if classic:
        table.add_column("Hits", justify="right")
        table.add_column("Net", justify="right")
    table.add_column("Hit rate", justify="right")
    table.add_column("Best")
    table.add_column("Worst")
    table.add_column("Regret*", justify="right")
    for m in result.managers:
        sw = m.swaps
        if sw is None:
            continue
        count = str(sw.moves) if sw.measured == sw.moves else f"{sw.measured} of {sw.moves}"
        if sw.set_aside:
            count = f"{count} ({format_gameweek_list(sw.set_aside)} set aside)"
        row = [
            rich_escape(m.manager_name),
            count,
            "-" if sw.total is None else f"{sw.total:+d}",
        ]
        if classic:
            row += [
                "-" if sw.hits is None else (f"-{sw.hits}" if sw.hits else "0"),
                "-" if sw.net_total is None else f"{sw.net_total:+d}",
            ]
        row += [
            "-" if sw.hit_rate is None else f"{sw.hit_rate:.0%}",
            "-" if sw.best is None else rich_escape(_move_label(sw.best)),
            "-" if sw.worst is None else rich_escape(_move_label(sw.worst)),
            "-" if sw.regret_total is None else f"{sw.regret_total:+d}",
        ]
        table.add_row(*row)
    console.print(table)
    hits_note = " Net takes off every hit taken." if classic else ""
    firm_note = (
        " Best and worst are drawn from firm pairings only." if classic else ""
    )
    wildcard_note = " (WC): made in a wildcard week." if any(
        m.swaps is not None and any(x is not None and x.wildcard for x in (m.swaps.best, m.swaps.worst))
        for m in result.managers
    ) else ""
    # The legend is part of reading the table, so it goes where the table does.
    console.print(
        "[dim]Gain: the incoming player's points while he stayed, minus the outgoing player's "
        f"over the same gameweeks; best and worst show the two (in v out).{hits_note}"
        f"{firm_note}{wildcard_note} * Regret: what the players let go "
        "have scored since, minus what their squad places produced, counted once per squad "
        "place; positive means keeping them would have done better.[/dim]",
    )
