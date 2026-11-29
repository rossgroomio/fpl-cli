"""Season-to-date league measures read back from the league-history ledger."""
# Pattern: direct-api (reads the local ledger only -- no network at all)

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING

import click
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

if TYPE_CHECKING:
    from fpl_cli.services.league_season import LeagueSeason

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
    and starters who returned a point or fewer. Draft leagues also get who
    held each player and which waiver claims were contested.

    Reads what `league-recap` has recorded each gameweek, so it needs no
    network. Gameweeks that could not be measured are named beneath the
    tables, never counted as zero.
    """
    from fpl_cli.services.league_history import LeagueHistoryStore, most_recent_captured_season
    from fpl_cli.services.league_season import (
        HINDSIGHT_MEASURES,
        build_league_season,
        serialize_contested_claim,
        serialize_manager_season,
        serialize_ownership,
    )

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

        result = build_league_season(store, through)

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
                    "qualifiers": result.qualifiers,
                },
                file=stdout,
            )
            return

        _render(result)


def _render(result: LeagueSeason) -> None:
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
    error_console.print(
        "[dim]* hindsight: the best valid eleven from the squad held, armband left where it "
        "was, and whether the benched keeper went on to outscore the one started[/dim]",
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

    error_console.print()
    for line in result.qualifiers:
        error_console.print(f"[dim]{rich_escape(line)}[/dim]")


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"
