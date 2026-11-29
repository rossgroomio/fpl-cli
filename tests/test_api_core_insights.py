"""Tests for CoreInsightsClient CSV fetching and parsing."""
from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
from httpx import Response

from fpl_cli.api.core_insights import (
    BASE_URL,
    PLAYERMATCHSTATS_REQUIRED_COLUMNS,
    PLAYERSTATS_REQUIRED_COLUMNS,
    CoreInsightsClient,
    make_core_insights_fetcher,
    parse_match_records,
    parse_player_lookup,
    season_dir,
)
from fpl_cli.api.dataset_fetcher import DatasetFetcher
from fpl_cli.season import core_insights_season, get_season_year, season_label

# Derived from the same helpers the client uses, so mocked URLs follow the
# season rollover instead of pinning the season these tests were written in.
CI_SEASON = core_insights_season()
CURRENT_SEASON = season_label()
PREVIOUS_SEASON = season_label(get_season_year() - 1)
PREVIOUS_DIR = season_dir(PREVIOUS_SEASON)
BASE = BASE_URL


@pytest.fixture(autouse=True)
def _reset_core_insights_session_cache():
    CoreInsightsClient._session_profiles = {}
    yield
    CoreInsightsClient._session_profiles = {}


def _make_fetcher(tmp_path: Path) -> DatasetFetcher:
    return DatasetFetcher(
        base_url=BASE_URL,
        cache_dir=tmp_path / "cache",
        ttl=timedelta(hours=4),
    )


# --- Sample CSV data ---

PLAYERS_CSV = (
    "player_code,player_id,first_name,second_name,web_name,team_code,position\n"
    "80201,100,Mohamed,Salah,Salah,14,Midfielder\n"
    "206325,200,Erling,Haaland,Haaland,43,Forward\n"
    "500000,300,Test,Keeper,Keeper,1,Goalkeeper\n"
)

# Cumulative playerstats with gw column. Player 100 has rows at GW5 and GW10.
PLAYERSTATS_CSV = (
    "id,now_cost,cost_change_start,total_points,minutes,starts,goals_scored,assists,"
    "expected_goals,expected_assists,expected_goal_involvements,gw,"
    "transfers_in_event,transfers_out_event\n"
    # Salah GW5 (intermediate snapshot)
    "100,13.2,7,120,1400,16,9,6,8.5,5.1,13.6,5,50000,20000\n"
    # Salah GW10 (latest = season aggregate)
    "100,13.5,10,265,2800,31,19,13,17.5,10.2,27.7,10,40000,30000\n"
    # Haaland GW10
    "200,15.2,7,220,2500,28,25,5,22.0,3.5,25.5,10,60000,20000\n"
    # Keeper GW10
    "300,4.5,0,80,900,10,0,0,0.0,0.0,0.0,10,1000,500\n"
)

# Last season's players.csv: player_id is season-local, so Salah and Haaland
# carry different ids from the current season's file above, and Haaland a
# different club.
PLAYERS_PREV_CSV = (
    "player_code,player_id,first_name,second_name,web_name,team_code,position\n"
    "80201,7,Mohamed,Salah,Salah,14,Midfielder\n"
    "206325,8,Erling,Haaland,Haaland,94,Forward\n"
)

# A completed season: a mid-season snapshot and the final GW38 row per player.
PLAYERSTATS_PREV_CSV = (
    "id,now_cost,cost_change_start,total_points,minutes,starts,goals_scored,assists,"
    "expected_goals,expected_assists,expected_goal_involvements,gw,"
    "transfers_in_event,transfers_out_event\n"
    "7,12.9,-1,150,1700,19,10,7,9.0,6.0,15.0,20,1000,2000\n"
    "7,12.5,-5,230,3200,36,18,12,16.0,10.5,26.5,38,1000,2000\n"
    "8,14.5,0,200,2900,33,22,4,20.0,3.0,23.0,38,500,500\n"
)

# Player not in players.csv
PLAYERSTATS_ORPHAN_CSV = (
    "id,now_cost,cost_change_start,total_points,minutes,starts,goals_scored,assists,"
    "expected_goals,expected_assists,expected_goal_involvements,gw,"
    "transfers_in_event,transfers_out_event\n"
    "999,5.0,0,10,100,1,0,0,0.0,0.0,0.0,5,100,50\n"
)

# Per-GW player_gameweek_stats for trend tests
_GW_HEADER = (
    "id,now_cost,transfers_in_event,transfers_out_event,web_name\n"
)


def _gw_rows(gw_data: list[tuple[int, float, int, int, str]]) -> str:
    """Build a GW CSV from (id, cost, in, out, name) tuples."""
    lines = [_GW_HEADER.strip()]
    for pid, cost, tin, tout, name in gw_data:
        lines.append(f"{pid},{cost},{tin},{tout},{name}")
    return "\n".join(lines) + "\n"


GW1_CSV = _gw_rows([
    (100, 13.0, 80000, 30000, "Salah"),
    (200, 15.0, 90000, 30000, "Haaland"),
])

GW2_CSV = _gw_rows([
    (100, 13.1, 70000, 30000, "Salah"),
    (200, 15.0, 50000, 20000, "Haaland"),
])

GW3_CSV = _gw_rows([
    (100, 13.2, 60000, 30000, "Salah"),
    (200, 14.9, 20000, 30000, "Haaland"),
])

GW4_CSV = _gw_rows([
    (100, 13.3, 55000, 35000, "Salah"),
    (200, 14.8, 15000, 35000, "Haaland"),
])

GW5_CSV = _gw_rows([
    (100, 13.4, 65000, 30000, "Salah"),
    (200, 14.8, 25000, 30000, "Haaland"),
])

GW6_CSV = _gw_rows([
    (100, 13.5, 75000, 30000, "Salah"),
    (200, 14.7, 10000, 25000, "Haaland"),
])

# DGW: same player appears twice in same GW file
GW_DGW_CSV = _gw_rows([
    (100, 13.0, 80000, 30000, "Salah"),
    (100, 13.0, 80000, 30000, "Salah"),  # duplicate
])


def _mock_gw_routes(gw_csvs: dict[int, str]):
    """Set up respx mocks for GW files. Missing GWs return 404."""
    for gw in range(1, 39):
        url = f"{BASE}/{CI_SEASON}/By Gameweek/GW{gw}/player_gameweek_stats.csv"
        if gw in gw_csvs:
            respx.get(url).mock(return_value=Response(200, text=gw_csvs[gw]))
        else:
            respx.get(url).mock(return_value=Response(404))


def _mock_season_files(
    directory: str, players: str | Response, stats: str | Response
) -> None:
    """Mock one season's root files; a Response stands in for an upstream failure."""
    respx.get(f"{BASE}/{directory}/players.csv").mock(
        return_value=players if isinstance(players, Response) else Response(200, text=players)
    )
    respx.get(f"{BASE}/{directory}/playerstats.csv").mock(
        return_value=stats if isinstance(stats, Response) else Response(200, text=stats)
    )


# --- Season aggregate tests ---

class TestSeasonAggregates:
    @respx.mock
    async def test_parse_playerstats_max_gw_per_player(self, tmp_path):
        """Season aggregates use the max-GW row per player."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_CSV)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        season_key = client._season_label
        assert season_key in data
        rows = data[season_key]
        assert len(rows) == 3

        salah = [r for r in rows if r.element_code == 80201][0]
        assert salah.total_points == 265  # GW10 row, not GW5
        assert salah.minutes == 2800
        assert salah.goals == 19
        assert salah.assists == 13
        assert salah.expected_goals == 17.5
        assert salah.season == season_key

    @respx.mock
    async def test_price_conversion(self, tmp_path):
        """now_cost is published in £m; cost_change_start is already in tenths."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_CSV)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        rows = data[client._season_label]
        salah = [r for r in rows if r.element_code == 80201][0]
        assert salah.end_cost == 135  # 13.5 * 10
        assert salah.start_cost == 125  # 135 - 10

        haaland = [r for r in rows if r.element_code == 206325][0]
        assert haaland.end_cost == 152  # 15.2 * 10
        assert haaland.start_cost == 145  # 152 - 7

    @respx.mock
    async def test_price_change_is_not_scaled_like_the_price(self, tmp_path):
        """A £0.3m drop is published as -3, not -0.3: scaling it too read as £3.0m."""
        csv = (
            "id,now_cost,cost_change_start,total_points,minutes,starts,goals_scored,"
            "assists,expected_goals,expected_assists,expected_goal_involvements,gw,"
            "transfers_in_event,transfers_out_event\n"
            "100,5.7,-3,120,2700,30,2,5,1.5,3.8,5.3,38,100,50\n"
        )
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=csv)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        row = data[client._season_label][0]
        assert row.end_cost == 57
        assert row.start_cost == 60

    @respx.mock
    async def test_price_rounding_edge_case(self, tmp_path):
        """Price with .x5 boundary rounds correctly."""
        csv = (
            "id,now_cost,cost_change_start,total_points,minutes,starts,goals_scored,"
            "assists,expected_goals,expected_assists,expected_goal_involvements,gw,"
            "transfers_in_event,transfers_out_event\n"
            "100,5.85,0,50,500,6,2,1,1.5,0.8,2.3,5,100,50\n"
        )
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=csv)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        salah = data[client._season_label][0]
        # round(5.85 * 10) = round(58.5) = 58 (Python banker's rounding)
        assert salah.end_cost == 58

    @respx.mock
    async def test_players_csv_join(self, tmp_path):
        """player_code, position, web_name populated from players.csv join."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_CSV)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        rows = data[client._season_label]
        salah = [r for r in rows if r.element_code == 80201][0]
        assert salah.position == "MID"
        assert salah.web_name == "Salah"
        assert salah.team_code == 14

        haaland = [r for r in rows if r.element_code == 206325][0]
        assert haaland.position == "FWD"

        keeper = [r for r in rows if r.element_code == 500000][0]
        assert keeper.position == "GK"

    @respx.mock
    async def test_defensive_and_gk_rates_are_parsed(self, tmp_path):
        """The four per-90 rates the DEF and GK quality ceilings budget for (#132)."""
        stats = (
            "id,now_cost,cost_change_start,total_points,minutes,starts,gw,"
            "defensive_contribution_per_90,saves_per_90,clean_sheets_per_90,"
            "expected_goals_conceded_per_90\n"
            "100,13.5,10,265,2800,31,38,5.2,0.0,0.41,1.05\n"
            "300,4.5,0,150,3420,38,38,0.11,3.42,0.45,0.95\n"
        )
        _mock_season_files(CI_SEASON, PLAYERS_CSV, stats)
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        keeper = [r for r in data[client._season_label] if r.element_code == 500000][0]
        assert keeper.saves_per_90 == 3.42
        assert keeper.clean_sheets_per_90 == 0.45
        assert keeper.expected_goals_conceded_per_90 == 0.95
        assert keeper.defensive_contribution_per_90 == 0.11

    @respx.mock
    async def test_absent_rate_columns_stay_none(self, tmp_path):
        """A season published before the columns existed says nothing, not zero.

        Zero is a measured value the scoring path reads as "bad at this";
        None tells the returnee radar to shrink the ceiling instead (#132).
        """
        _mock_season_files(CI_SEASON, PLAYERS_CSV, PLAYERSTATS_CSV)
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        keeper = [r for r in data[client._season_label] if r.element_code == 500000][0]
        assert keeper.defensive_contribution_per_90 is None
        assert keeper.saves_per_90 is None
        assert keeper.clean_sheets_per_90 is None
        assert keeper.expected_goals_conceded_per_90 is None

    @respx.mock
    async def test_blank_and_non_numeric_rates_stay_none(self, tmp_path):
        """A present-but-empty cell is no more a zero than a missing column."""
        stats = (
            "id,now_cost,cost_change_start,total_points,minutes,starts,gw,"
            "defensive_contribution_per_90,saves_per_90,clean_sheets_per_90,"
            "expected_goals_conceded_per_90\n"
            "300,4.5,0,150,3420,38,38,,n/a,0.45,0.95\n"
        )
        _mock_season_files(CI_SEASON, PLAYERS_CSV, stats)
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        keeper = [r for r in data[client._season_label] if r.element_code == 500000][0]
        assert keeper.defensive_contribution_per_90 is None
        assert keeper.saves_per_90 is None
        # The rows that did parse are unaffected.
        assert keeper.clean_sheets_per_90 == 0.45

    @respx.mock
    @pytest.mark.parametrize("token", ["nan", "NaN", "inf", "-inf", "Infinity"])
    async def test_non_finite_rates_stay_none(self, tmp_path, token: str):
        """`float()` parses these without raising, and both outcomes are bad.

        Every one of these columns is a count-over-minutes division upstream,
        so a zero-minute row can serialise as either token. A NaN reaching
        `normalise_score` raises out of `round()` and takes `fpl returnees`
        down for the whole pool; an inf saturates its weight cap and credits
        the maximum for a signal nobody recorded — the exact inverse of the
        None-not-zero rule these fields exist for.
        """
        stats = (
            "id,now_cost,cost_change_start,total_points,minutes,starts,gw,"
            "defensive_contribution_per_90,saves_per_90,clean_sheets_per_90,"
            "expected_goals_conceded_per_90\n"
            f"300,4.5,0,150,3420,38,38,{token},{token},{token},{token}\n"
        )
        _mock_season_files(CI_SEASON, PLAYERS_CSV, stats)
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        keeper = [r for r in data[client._season_label] if r.element_code == 500000][0]
        assert keeper.defensive_contribution_per_90 is None
        assert keeper.saves_per_90 is None
        assert keeper.clean_sheets_per_90 is None
        assert keeper.expected_goals_conceded_per_90 is None

    @respx.mock
    async def test_orphan_player_skipped(self, tmp_path):
        """Player in playerstats but not in players.csv is skipped."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_ORPHAN_CSV)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        assert data[client._season_label] == []

    @respx.mock
    async def test_empty_playerstats(self, tmp_path):
        """Empty playerstats returns empty list."""
        header_only = (
            "id,now_cost,cost_change_start,total_points,minutes,starts,goals_scored,"
            "assists,expected_goals,expected_assists,expected_goal_involvements,gw,"
            "transfers_in_event,transfers_out_event\n"
        )
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=header_only)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        assert data[client._season_label] == []

    @respx.mock
    async def test_session_cache(self, tmp_path):
        """get_all_player_histories caches at class level."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        route = respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_CSV)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            profiles1 = await client.get_all_player_histories()
            profiles2 = await client.get_all_player_histories()

        assert profiles1 is profiles2
        assert route.call_count == 1

    @respx.mock
    async def test_get_all_player_histories(self, tmp_path):
        """Profiles keyed by element_code with computed signals."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_CSV)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            profiles = await client.get_all_player_histories()

        assert 80201 in profiles
        assert 206325 in profiles
        assert profiles[80201].web_name == "Salah"
        assert profiles[206325].current_position == "FWD"

    @respx.mock
    async def test_build_profile_sets_reliability(self, tmp_path):
        """reliability field is populated; current_gw tracked from max GW in data."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_CSV)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            profiles = await client.get_all_player_histories()

        # current_gw = 10 (max GW in test data)
        assert client._current_gw == 10
        # Salah has starts=31 at GW10; normalised = 31/10 > 1.0 -> clamped to 1.0
        assert profiles[80201].reliability == 1.0
        # Keeper has starts=10 at GW10; normalised = 10/10 = 1.0 -> clamped to 1.0
        assert profiles[500000].reliability == 1.0

    @respx.mock
    async def test_get_player_history_found(self, tmp_path):
        """Known element_code returns profile with seasons."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_CSV)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_player_history(80201)
        assert result is not None
        assert result.element_code == 80201
        assert result.web_name == "Salah"
        assert len(result.seasons) == 1

    @respx.mock
    async def test_get_player_history_not_found(self, tmp_path):
        """Unknown element_code returns None."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_CSV)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_player_history(99999)
        assert result is None


class TestMultiSeason:
    """#101: last season served by Core-Insights alongside the one in progress."""

    def test_default_window_is_the_current_season_alone(self, tmp_path):
        client = CoreInsightsClient(_make_fetcher(tmp_path))
        assert client.seasons == (CURRENT_SEASON,)
        assert client._ci_season == CI_SEASON

    def test_season_dir_is_the_dataset_directory_form(self):
        assert season_dir("2025-26") == "2025-2026"
        with pytest.raises(ValueError):
            season_dir("2025-2026")

    @respx.mock
    async def test_profiles_span_both_seasons_joined_on_each_seasons_own_ids(self, tmp_path):
        _mock_season_files(CI_SEASON, PLAYERS_CSV, PLAYERSTATS_CSV)
        _mock_season_files(PREVIOUS_DIR, PLAYERS_PREV_CSV, PLAYERSTATS_PREV_CSV)
        async with CoreInsightsClient(
            _make_fetcher(tmp_path), seasons=(PREVIOUS_SEASON, CURRENT_SEASON)
        ) as client:
            profiles = await client.get_all_player_histories()

        previous, current = profiles[80201].seasons
        assert (previous.season, current.season) == (PREVIOUS_SEASON, CURRENT_SEASON)
        # The GW38 row, joined through last season's own ids (7, not 100).
        assert (previous.total_points, previous.minutes, previous.starts) == (230, 3200, 36)
        assert (previous.end_cost, previous.start_cost) == (125, 130)
        assert current.total_points == 265
        # Each season's team_code is that season's club.
        assert [s.team_code for s in profiles[206325].seasons] == [94, 43]
        assert len(profiles[80201].pts_per_90) == 2

    @respx.mock
    async def test_session_cache_is_keyed_by_the_season_window(self, tmp_path):
        # A default single-season client (the match-stats call site) running
        # first must not hand its profiles to the provider's two-season one.
        _mock_season_files(CI_SEASON, PLAYERS_CSV, PLAYERSTATS_CSV)
        _mock_season_files(PREVIOUS_DIR, PLAYERS_PREV_CSV, PLAYERSTATS_PREV_CSV)
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as single:
            single_profiles = await single.get_all_player_histories()
        async with CoreInsightsClient(
            _make_fetcher(tmp_path), seasons=(PREVIOUS_SEASON, CURRENT_SEASON)
        ) as both:
            both_profiles = await both.get_all_player_histories()

        assert [s.season for s in single_profiles[80201].seasons] == [CURRENT_SEASON]
        assert [s.season for s in both_profiles[80201].seasons] == [PREVIOUS_SEASON, CURRENT_SEASON]
        assert await both.get_all_player_histories() is both_profiles

    @respx.mock
    async def test_current_gw_comes_from_the_season_in_progress(self, tmp_path):
        _mock_season_files(CI_SEASON, PLAYERS_CSV, PLAYERSTATS_CSV)
        _mock_season_files(PREVIOUS_DIR, PLAYERS_PREV_CSV, PLAYERSTATS_PREV_CSV)
        async with CoreInsightsClient(
            _make_fetcher(tmp_path), seasons=(PREVIOUS_SEASON, CURRENT_SEASON)
        ) as client:
            await client._fetch_season_data()

        # Not the 38 the completed season reaches: reliability's denominator
        # and the pre-GW10 exclusion both key off the season in progress.
        assert client._current_gw == 10

    @respx.mock
    async def test_completed_season_files_use_the_historical_ttl(self, tmp_path):
        _mock_season_files(CI_SEASON, PLAYERS_CSV, PLAYERSTATS_CSV)
        _mock_season_files(PREVIOUS_DIR, PLAYERS_PREV_CSV, PLAYERSTATS_PREV_CSV)
        fetcher = _make_fetcher(tmp_path)
        with patch.object(fetcher, "get", wraps=fetcher.get) as spy:
            async with CoreInsightsClient(
                fetcher, seasons=(PREVIOUS_SEASON, CURRENT_SEASON)
            ) as client:
                await client._fetch_season_data()

        ttls = {call.args[0]: call.kwargs.get("ttl") for call in spy.call_args_list}
        assert ttls[f"{PREVIOUS_DIR}/players.csv"] == CoreInsightsClient.HISTORICAL_TTL
        assert ttls[f"{PREVIOUS_DIR}/playerstats.csv"] == CoreInsightsClient.HISTORICAL_TTL
        assert ttls[f"{CI_SEASON}/players.csv"] is None
        assert ttls[f"{CI_SEASON}/playerstats.csv"] is None

    @respx.mock
    async def test_unpublished_season_degrades_to_a_warning(self, tmp_path, caplog):
        _mock_season_files(CI_SEASON, PLAYERS_CSV, PLAYERSTATS_CSV)
        _mock_season_files(PREVIOUS_DIR, Response(404), Response(404))
        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(
                _make_fetcher(tmp_path), seasons=(PREVIOUS_SEASON, CURRENT_SEASON)
            ) as client:
                data = await client._fetch_season_data()

        assert data[PREVIOUS_SEASON] == []
        assert len(data[CURRENT_SEASON]) == 3
        assert f"not available for season {PREVIOUS_SEASON}" in caplog.text

    @respx.mock
    async def test_unpublished_current_season_keeps_the_completed_one(self, tmp_path, caplog):
        # The rollover case: the new directory does not exist yet, which
        # used to fail every profile rather than just the empty season.
        _mock_season_files(CI_SEASON, Response(404), Response(404))
        _mock_season_files(PREVIOUS_DIR, PLAYERS_PREV_CSV, PLAYERSTATS_PREV_CSV)
        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(
                _make_fetcher(tmp_path), seasons=(PREVIOUS_SEASON, CURRENT_SEASON)
            ) as client:
                profiles = await client.get_all_player_histories()

        assert [s.season for s in profiles[80201].seasons] == [PREVIOUS_SEASON]
        assert f"not available for season {CURRENT_SEASON}" in caplog.text

    @respx.mock
    async def test_other_upstream_failures_still_propagate(self, tmp_path):
        _mock_season_files(CI_SEASON, PLAYERS_CSV, PLAYERSTATS_CSV)
        _mock_season_files(PREVIOUS_DIR, PLAYERS_PREV_CSV, Response(500))
        with pytest.raises(httpx.HTTPStatusError):
            async with CoreInsightsClient(
                _make_fetcher(tmp_path), seasons=(PREVIOUS_SEASON, CURRENT_SEASON)
            ) as client:
                await client._fetch_season_data()

    @respx.mock
    async def test_per_gameweek_files_are_read_for_the_season_in_progress_only(self, tmp_path):
        _mock_gw_routes({1: GW1_CSV, 2: GW2_CSV})
        _mock_season_files(CI_SEASON, PLAYERS_CSV, PLAYERSTATS_CSV)
        async with CoreInsightsClient(
            _make_fetcher(tmp_path), seasons=(PREVIOUS_SEASON, CURRENT_SEASON)
        ) as client:
            trends = await client.get_gw_trends()

        assert trends[100].gw_count == 2
        assert not any(
            call.request.url.path.startswith(f"/{PREVIOUS_DIR}/") for call in respx.calls
        )


# --- GW trend tests ---

class TestGwTrends:
    @respx.mock
    async def test_basic_parsing(self, tmp_path):
        """Per-GW files parsed into GwTrendProfile objects."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        gws = {1: GW1_CSV, 2: GW2_CSV, 3: GW3_CSV, 4: GW4_CSV, 5: GW5_CSV, 6: GW6_CSV}
        _mock_gw_routes(gws)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            trends = await client.get_gw_trends()

        assert len(trends) == 2
        assert 100 in trends
        assert 200 in trends

        salah = trends[100]
        assert salah.web_name == "Salah"
        assert salah.code == 80201  # players.csv's player_code for the same season-local id
        assert salah.price_start == 130  # 13.0 * 10
        assert salah.price_current == 135  # 13.5 * 10
        assert salah.price_change == 5
        assert salah.gw_count == 6
        assert salah.latest_gw == 6
        assert salah.first_gw == 1

    @respx.mock
    async def test_a_player_missing_from_players_csv_has_no_code(self, tmp_path):
        """No guess from elsewhere: a trend row's code comes from its own season's list or not at all (#419)."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        _mock_gw_routes({1: _gw_rows([(777, 5.0, 100, 50, "Newcomer")])})

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            trends = await client.get_gw_trends()

        assert trends[777].code is None

    @respx.mock
    async def test_falling_price(self, tmp_path):
        """Haaland's price falls - negative change and slope."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        gws = {1: GW1_CSV, 2: GW2_CSV, 3: GW3_CSV, 4: GW4_CSV, 5: GW5_CSV, 6: GW6_CSV}
        _mock_gw_routes(gws)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            trends = await client.get_gw_trends()

        haaland = trends[200]
        assert haaland.price_start == 150
        assert haaland.price_current == 147
        assert haaland.price_change == -3
        assert haaland.price_slope < 0

    @respx.mock
    async def test_transfers_balance_computed(self, tmp_path):
        """transfers_balance = transfers_in_event - transfers_out_event."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        _mock_gw_routes({1: GW1_CSV})

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            trends = await client.get_gw_trends()

        salah = trends[100]
        # GW1: 80000 - 30000 = 50000
        assert salah.transfer_momentum == 50000

    @respx.mock
    async def test_404_gw_skipped(self, tmp_path):
        """404 on unplayed GW files are skipped gracefully."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        # Only GW1 and GW2 exist, rest 404
        _mock_gw_routes({1: GW1_CSV, 2: GW2_CSV})

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            trends = await client.get_gw_trends()

        assert trends[100].gw_count == 2
        assert trends[100].latest_gw == 2

    @respx.mock
    async def test_all_gws_404_returns_empty(self, tmp_path):
        """All GW files 404 returns empty dict."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        _mock_gw_routes({})

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            trends = await client.get_gw_trends()

        assert trends == {}

    @respx.mock
    async def test_dgw_deduplication(self, tmp_path):
        """DGW rows deduplicated - one entry per player per GW."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        _mock_gw_routes({1: GW_DGW_CSV})

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            trends = await client.get_gw_trends()

        assert trends[100].gw_count == 1

    @respx.mock
    async def test_gw_cache(self, tmp_path):
        """Second get_gw_trends call reuses cached rows."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        _mock_gw_routes({1: GW1_CSV, 2: GW2_CSV})

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            await client.get_gw_trends()
            await client.get_gw_trends()

        # players.csv fetched once, GW files fetched once each
        # (38 GW requests + 1 players request = 39 total, not 77)
        assert respx.calls.call_count == 39


class TestGwTrendWindowing:
    @respx.mock
    async def test_last_n_slices(self, tmp_path):
        """last_n=4 on 6-GW data returns last 4 GWs only."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        gws = {1: GW1_CSV, 2: GW2_CSV, 3: GW3_CSV, 4: GW4_CSV, 5: GW5_CSV, 6: GW6_CSV}
        _mock_gw_routes(gws)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            trends = await client.get_gw_trends(last_n=4)

        salah = trends[100]
        assert salah.gw_count == 4
        assert salah.first_gw == 3
        assert salah.latest_gw == 6
        assert salah.price_start == 132  # GW3: 13.2 * 10
        assert salah.price_current == 135  # GW6: 13.5 * 10

    @respx.mock
    async def test_momentum_window(self, tmp_path):
        """Without last_n, momentum uses MOMENTUM_WINDOW."""
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        gws = {1: GW1_CSV, 2: GW2_CSV, 3: GW3_CSV, 4: GW4_CSV, 5: GW5_CSV, 6: GW6_CSV}
        _mock_gw_routes(gws)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            trends = await client.get_gw_trends()

        salah = trends[100]
        # MOMENTUM_WINDOW=5, last 5 GWs (2-6) balances:
        # GW2: 70000-30000=40000, GW3: 60000-30000=30000, GW4: 55000-35000=20000,
        # GW5: 65000-30000=35000, GW6: 75000-30000=45000
        assert salah.transfer_momentum == 170000


# --- Match-level CSV fixtures (per-GW structure) ---

# Per-GW fixtures mirror the Core-Insights layout:
#   By Tournament/Premier League/GW{n}/matches.csv
#   By Tournament/Premier League/GW{n}/playermatchstats.csv
#
# matches.csv names its clubs by club code, as players.csv does, so the real
# codes are used here. Man City's 43 and Burnley's 90 are impossible as 1-20
# team ids, which keeps the fixture from passing for a list of ids (#423).

_PL_PREFIX = f"{CI_SEASON}/By Tournament/Premier League"

GW1_MATCHES = (
    "match_id,gameweek,tournament,home_team,away_team,home_team_elo,away_team_elo\n"
    "m1,1,prem,14,43,1800.0,1750.0\n"  # Liverpool (14) home vs Man City (43)
)
GW1_STATS = (
    "player_id,match_id,minutes_played,xg,xa,penalties_scored,penalties_missed,"
    "total_shots,chances_created,touches_opposition_box,clearances,blocks,"
    "interceptions,tackles_won,recoveries,saves,xgot_faced,goals_prevented\n"
    "100,m1,90,0.60,0.30,1,0,4,2,8,0,0,0,0,0,0,0.0,0.0\n"
    "200,m1,90,0.80,0.10,0,0,5,1,10,0,0,0,0,0,0,0.0,0.0\n"
)

GW2_MATCHES = (
    "match_id,gameweek,tournament,home_team,away_team,home_team_elo,away_team_elo\n"
    "m2,2,prem,43,14,1760.0,1810.0\n"  # Man City home vs Liverpool
)
GW2_STATS = (
    "player_id,match_id,minutes_played,xg,xa,penalties_scored,penalties_missed,"
    "total_shots,chances_created,touches_opposition_box\n"
    "100,m2,45,0.20,0.15,0,0,2,1,3\n"
)

GW4_MATCHES = (
    "match_id,gameweek,tournament,home_team,away_team,home_team_elo,away_team_elo\n"
    "m4,4,prem,90,14,1550.0,1820.0\n"  # Burnley (90) home vs Liverpool
)
GW4_STATS = (
    "player_id,match_id,minutes_played,xg,xa,penalties_scored,penalties_missed,"
    "total_shots,chances_created,touches_opposition_box\n"
    "100,m4,90,0.50,0.20,0,1,3,2,6\n"
)

# current_gw for tests: 6 means we fetch GWs 1-5 (last 12 capped to available)
TEST_CURRENT_GW = 6


def _mock_gw(gw: int, matches_csv: str, stats_csv: str):
    """Mock both per-GW CSV endpoints for a single gameweek."""
    respx.get(f"{BASE}/{_PL_PREFIX}/GW{gw}/matches.csv").mock(
        return_value=Response(200, text=matches_csv)
    )
    respx.get(f"{BASE}/{_PL_PREFIX}/GW{gw}/playermatchstats.csv").mock(
        return_value=Response(200, text=stats_csv)
    )


def _mock_gw_404(gw: int):
    """Mock a gameweek where CSVs are not yet available."""
    respx.get(f"{BASE}/{_PL_PREFIX}/GW{gw}/matches.csv").mock(
        return_value=Response(404)
    )
    respx.get(f"{BASE}/{_PL_PREFIX}/GW{gw}/playermatchstats.csv").mock(
        return_value=Response(404)
    )


def _mock_players():
    respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
        return_value=Response(200, text=PLAYERS_CSV)
    )


def _lookup():
    return parse_player_lookup(PLAYERS_CSV)[0]


def _mock_standard_gws():
    """Mock GW1, GW2, GW4 with data; GW3, GW5 as 404 (not yet played)."""
    _mock_gw(1, GW1_MATCHES, GW1_STATS)
    _mock_gw(2, GW2_MATCHES, GW2_STATS)
    _mock_gw_404(3)
    _mock_gw(4, GW4_MATCHES, GW4_STATS)
    _mock_gw_404(5)


class TestMatchStats:
    @respx.mock
    async def test_happy_path_joins_across_gameweeks(self, tmp_path):
        """Per-GW CSVs joined correctly across multiple gameweeks."""
        _mock_players()
        _mock_standard_gws()

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(TEST_CURRENT_GW)

        assert 100 in result
        salah_records = result[100]
        assert len(salah_records) == 3
        assert {r["gameweek"] for r in salah_records} == {1, 2, 4}

    @respx.mock
    async def test_opponent_elo_home_player(self, tmp_path):
        """Home player gets away team's Elo as opponent_elo; is_home=True."""
        _mock_players()
        _mock_standard_gws()

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(TEST_CURRENT_GW)

        gw1 = next(r for r in result[100] if r["gameweek"] == 1)
        assert gw1["is_home"] is True
        assert gw1["opponent_elo"] == 1750.0  # away_team_elo for m1

    @respx.mock
    async def test_opponent_elo_away_player(self, tmp_path):
        """Away player gets home team's Elo as opponent_elo; is_home=False."""
        _mock_players()
        _mock_standard_gws()

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(TEST_CURRENT_GW)

        gw2 = next(r for r in result[100] if r["gameweek"] == 2)
        assert gw2["is_home"] is False
        assert gw2["opponent_elo"] == 1760.0  # home_team_elo for m2

    @respx.mock
    async def test_npxg_fields_parsed(self, tmp_path):
        """penalties_scored, penalties_missed, xg, minutes_played parsed correctly."""
        _mock_players()
        _mock_standard_gws()

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(TEST_CURRENT_GW)

        gw1 = next(r for r in result[100] if r["gameweek"] == 1)
        assert gw1["xg"] == 0.60
        assert gw1["penalties_scored"] == 1
        assert gw1["penalties_missed"] == 0
        assert gw1["minutes_played"] == 90

        gw4 = next(r for r in result[100] if r["gameweek"] == 4)
        assert gw4["penalties_scored"] == 0
        assert gw4["penalties_missed"] == 1

    @respx.mock
    async def test_extended_fields_parsed(self, tmp_path):
        """New extended fields (xa, shots, involvement, GK) parsed correctly."""
        _mock_players()
        _mock_standard_gws()

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(TEST_CURRENT_GW)

        gw1 = next(r for r in result[100] if r["gameweek"] == 1)
        assert gw1["xa"] == 0.30
        assert gw1["total_shots"] == 4
        assert gw1["chances_created"] == 2
        assert gw1["touches_opposition_box"] == 8

    @respx.mock
    async def test_missing_xa_defaults_to_zero(self, tmp_path):
        """Row without xa column defaults to 0.0."""
        stats_no_xa = (
            "player_id,match_id,minutes_played,xg\n"
            "100,m1,90,0.50\n"
        )
        _mock_players()
        _mock_gw(1, GW1_MATCHES, stats_no_xa)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(2)

        gw1 = result[100][0]
        assert gw1["xa"] == 0.0
        assert gw1["total_shots"] == 0
        assert gw1["clearances"] == 0
        assert gw1["saves"] == 0

    @respx.mock
    async def test_missing_saves_empty_string_parses_as_zero(self, tmp_path):
        """Empty string for saves parses as 0."""
        stats_empty_saves = (
            "player_id,match_id,minutes_played,xg,saves\n"
            "100,m1,90,0.50,\n"
        )
        _mock_players()
        _mock_gw(1, GW1_MATCHES, stats_empty_saves)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(2)

        gw1 = result[100][0]
        assert gw1["saves"] == 0

    @respx.mock
    async def test_extended_fields_missing_columns_default(self, tmp_path):
        """When CSV lacks extended columns entirely, all default to 0."""
        _mock_players()
        _mock_gw(1, GW1_MATCHES, (
            "player_id,match_id,minutes_played,xg\n"
            "100,m1,90,0.50\n"
        ))

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(2)

        gw1 = result[100][0]
        assert gw1["xa"] == 0.0
        assert gw1["tackles_won"] == 0
        assert gw1["xgot_faced"] == 0.0
        assert gw1["goals_prevented"] == 0.0
        assert gw1["recoveries"] == 0

    @respx.mock
    async def test_missing_penalties_field_reads_as_unknown(self, tmp_path):
        """Row without penalties_scored/missed carries None, not 0 (#438).

        A 0 left penalties inside npxG for every taker; None keeps the row
        for the consistency signals and takes it out of the adjusted rate.
        """
        stats_no_pen = (
            "player_id,match_id,minutes_played,xg\n"
            "100,m1,90,0.50\n"
        )
        _mock_players()
        _mock_gw(1, GW1_MATCHES, stats_no_pen)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(2)

        gw1 = result[100][0]
        assert gw1["penalties_scored"] is None
        assert gw1["penalties_missed"] is None

    @respx.mock
    async def test_orphaned_player_stat_row_skipped(self, tmp_path):
        """Player stat row with match_id not in matches.csv is silently dropped."""
        stats_orphan = (
            "player_id,match_id,minutes_played,xg,penalties_scored,penalties_missed\n"
            "100,orphan_id,90,0.5,0,0\n"
        )
        _mock_players()
        _mock_gw(1, GW1_MATCHES, stats_orphan)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(2)

        assert 100 not in result

    @respx.mock
    async def test_single_gw_404_skipped_others_still_parsed(self, tmp_path):
        """404 on one GW is tolerated; other GWs still parsed."""
        _mock_players()
        _mock_gw(1, GW1_MATCHES, GW1_STATS)
        _mock_gw_404(2)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(3)

        assert 100 in result
        assert len(result[100]) == 1
        assert result[100][0]["gameweek"] == 1

    @respx.mock
    async def test_all_gws_404_returns_empty(self, tmp_path):
        """All GWs 404 returns empty dict, no exception."""
        _mock_players()
        _mock_gw_404(1)
        _mock_gw_404(2)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(3)

        assert result == {}

    @respx.mock
    async def test_caching_no_second_fetch(self, tmp_path):
        """Second call returns cached result without additional HTTP requests."""
        _mock_players()
        route = respx.get(f"{BASE}/{_PL_PREFIX}/GW1/matches.csv").mock(
            return_value=Response(200, text=GW1_MATCHES)
        )
        respx.get(f"{BASE}/{_PL_PREFIX}/GW1/playermatchstats.csv").mock(
            return_value=Response(200, text=GW1_STATS)
        )

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            first = await client.get_match_stats(2)
            second = await client.get_match_stats(2)

        assert first is second
        assert route.call_count == 1


class TestFactory:
    def test_make_core_insights_fetcher(self):
        """Factory creates fetcher with correct cache subdirectory."""
        with patch("fpl_cli.paths.user_cache_dir", return_value=Path("/fake/cache")):
            fetcher = make_core_insights_fetcher()
        assert str(fetcher.cache_dir).endswith("core-insights")
        assert fetcher.base_url == BASE_URL


class TestContractTripwires:
    """Upstream schema drift degrades with a warning, never silently (#97)."""

    @respx.mock
    async def test_players_csv_missing_column_warns_and_degrades(self, tmp_path, caplog):
        drifted = PLAYERS_CSV.replace("player_id", "fpl_id")
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=drifted)
        )
        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                lookup = await client._fetch_player_lookup()

        assert lookup == {}
        assert "players.csv" in caplog.text
        assert "player_id" in caplog.text

    @respx.mock
    async def test_playerstats_missing_column_warns_and_degrades(self, tmp_path, caplog):
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        drifted = PLAYERSTATS_CSV.replace(",gw,", ",gameweek,")
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=drifted)
        )
        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                data = await client._fetch_season_data()

        assert all(rows == [] for rows in data.values())
        assert "playerstats.csv" in caplog.text
        assert "gw" in caplog.text

    @respx.mock
    async def test_playerstats_rows_unmatched_by_lookup_warn(self, tmp_path, caplog):
        # Rows read but none survive (every id is missing from players.csv):
        # non-empty input, empty output — the silent shape #97 exists to name.
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_ORPHAN_CSV)
        )
        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                data = await client._fetch_season_data()

        assert all(rows == [] for rows in data.values())
        assert "none could be parsed" in caplog.text

    @respx.mock
    async def test_blank_elo_keeps_the_record_with_unknown_elo(self, tmp_path, caplog):
        # #142 / #431 upstream: the columns are all there and the Elo values
        # are blank. Dropping the row threw away the match's xG and minutes
        # too, so it stays, with an Elo scoring reads as a neutral opponent.
        blank_elo = (
            "match_id,gameweek,tournament,home_team,away_team,"
            "home_team_elo,away_team_elo\n"
            "m1,1,prem,14,43,,\n"
        )
        _mock_players()
        _mock_gw(1, blank_elo, GW1_STATS)

        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                result = await client.get_match_stats(2)

        assert result[100][0]["opponent_elo"] is None
        assert result[100][0]["xg"] == 0.60
        assert result[200][0]["opponent_elo"] is None
        assert caplog.text == ""

    @respx.mock
    async def test_one_blank_side_leaves_only_its_opponents_unknown(self, tmp_path):
        # Man City's Elo is blank: Liverpool's player loses his opponent's
        # rating, City's player still has Liverpool's.
        one_side = (
            "match_id,gameweek,tournament,home_team,away_team,"
            "home_team_elo,away_team_elo\n"
            "m1,1,prem,14,43,1800.0,\n"
        )
        _mock_players()
        _mock_gw(1, one_side, GW1_STATS)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(2)

        assert result[100][0]["opponent_elo"] is None
        assert result[200][0]["opponent_elo"] == 1800.0

    @pytest.mark.parametrize("raw", ["", "  ", "0", "-5", "nan", "inf"])
    def test_elo_that_is_no_rating_reads_as_unknown(self, raw):
        matches = (
            "match_id,gameweek,tournament,home_team,away_team,"
            f"home_team_elo,away_team_elo\nm1,1,prem,14,43,{raw},{raw}\n"
        )
        records, rows_read = parse_match_records(matches, GW1_STATS, _lookup())

        assert rows_read == 2
        assert [r["opponent_elo"] for rs in records.values() for r in rs] == [None, None]

    @pytest.mark.parametrize("raw", ["n/a", '"1,812"'])
    def test_text_where_elo_belongs_drops_the_row(self, raw):
        # Only a blank cell is the documented upstream shape. Text there is a
        # format change, and reading it as unknown would turn drift into a
        # quiet loss of the adjustment the doctor calls a backfill.
        matches = (
            "match_id,gameweek,tournament,home_team,away_team,"
            f"home_team_elo,away_team_elo\nm1,1,prem,14,43,{raw},1750.0\n"
        )
        records, rows_read = parse_match_records(matches, GW1_STATS, _lookup())

        assert rows_read == 2
        assert records == {}

    def test_row_cut_short_before_its_elo_reads_as_unknown(self):
        # csv.DictReader fills a short row with None, and float(None) raised a
        # TypeError nothing caught, which cost every gameweek's match data.
        matches = (
            "match_id,gameweek,tournament,home_team,away_team,"
            "home_team_elo,away_team_elo\nm1,1,prem,14,43,1800.0\n"
        )
        records, _ = parse_match_records(matches, GW1_STATS, _lookup())

        assert records[100][0]["opponent_elo"] is None
        assert records[200][0]["opponent_elo"] == 1800.0

    def test_row_cut_short_before_its_xg_drops(self):
        stats = "player_id,match_id,minutes_played,xg\n100,m1,90\n"
        records, rows_read = parse_match_records(GW1_MATCHES, stats, _lookup())

        assert rows_read == 1
        assert records == {}

    @respx.mock
    async def test_blank_xg_is_a_match_with_no_shot(self, tmp_path, caplog):
        # #431: 2025-26 wrote xg 0 for a player who took no shot; 2026-27
        # leaves it blank, along with total_shots. Dropping those rows kept
        # only the matches a player shot in, so his npxG/90 read high.
        no_shot = (
            "player_id,match_id,minutes_played,xg,xa,total_shots\n"
            "100,m1,90,,0.2,\n"
            "200,m1,0.0,,,\n"
        )
        _mock_players()
        _mock_gw(1, GW1_MATCHES, no_shot)

        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                result = await client.get_match_stats(2)

        assert result[100][0]["xg"] == 0.0
        assert result[100][0]["minutes_played"] == 90
        assert result[100][0]["xa"] == 0.2
        assert result[200][0]["minutes_played"] == 0
        assert caplog.text == ""

    @pytest.mark.parametrize("raw", ["", "  ", "nan", "inf"])
    def test_xg_with_no_number_is_zero_when_no_shot(self, raw):
        stats = f"player_id,match_id,minutes_played,xg,total_shots\n100,m1,90,{raw},\n"
        records, _ = parse_match_records(GW1_MATCHES, stats, _lookup())

        assert records[100][0]["xg"] == 0.0

    @pytest.mark.parametrize(
        ("shots", "scored", "missed"), [("3", "", ""), ("", "1", ""), ("", "", "1")]
    )
    def test_blank_xg_beside_a_shot_drops_the_row(self, shots, scored, missed):
        # With a shot or a penalty recorded, a blank xG is missing, not zero: a
        # feed not filled in yet would otherwise read as a run of 0.0 xG (or
        # -0.76 npxG for the penalty taker) and override Understat's figure.
        stats = (
            "player_id,match_id,minutes_played,xg,total_shots,"
            "penalties_scored,penalties_missed\n"
            f"100,m1,90,,{shots},{scored},{missed}\n"
        )
        records, rows_read = parse_match_records(GW1_MATCHES, stats, _lookup())

        assert rows_read == 1
        assert records == {}

    @respx.mock
    async def test_missing_elo_column_still_drops_the_row(self, tmp_path):
        # The column is part of the contract (`fpl doctor --providers` names
        # it as missing); only a blank cell is an Elo not filled in yet.
        no_elo = (
            "match_id,gameweek,tournament,home_team,away_team\n"
            "m1,1,prem,14,43\n"
        )
        _mock_players()
        _mock_gw(1, no_elo, GW1_STATS)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(2)

        assert result == {}

    @respx.mock
    async def test_unjoinable_matches_yield_no_records_and_warn(self, tmp_path, caplog):
        unjoinable = (
            "match_id,gameweek,tournament,home_team,away_team,"
            "home_team_elo,away_team_elo\n"
            "m1,,prem,,43,1800.0,1750.0\n"
        )
        _mock_players()
        _mock_gw(1, unjoinable, GW1_STATS)

        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                result = await client.get_match_stats(2)

        assert result == {}
        assert "parsed to 0 records" in caplog.text
        assert "opponent-adjusted xG signals" in caplog.text

    @respx.mock
    async def test_the_newest_gameweek_collapsing_warns_short_of_zero(self, tmp_path, caplog):
        # #431's runtime shape: enough survived to stay clear of the
        # zero-records warning, so the collapse went unannounced. Judged per
        # gameweek, because across the window the two intact gameweeks keep
        # 3 of 5 rows, which a total would have read as fine.
        _mock_players()
        _mock_gw(1, GW1_MATCHES, GW1_STATS)
        _mock_gw(2, GW2_MATCHES, GW2_STATS)
        unjoinable = (
            "match_id,gameweek,tournament,home_team,away_team,"
            "home_team_elo,away_team_elo\n"
            "m3,,prem,,14,1760.0,1810.0\n"
        )
        stats = "player_id,match_id,minutes_played,xg\n100,m3,90,0.2\n200,m3,90,0.3\n"
        _mock_gw(3, unjoinable, stats)

        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                result = await client.get_match_stats(4)

        assert sum(len(rs) for rs in result.values()) == 3
        assert "kept under half their player-match rows in GW3 (0 of 2)" in caplog.text
        assert "GW1" not in caplog.text
        assert "parsed to 0 records" not in caplog.text

    @respx.mock
    async def test_a_minority_of_rows_dropping_stays_quiet(self, tmp_path, caplog):
        # A player missing from players.csv or an orphaned match row is
        # ordinary; the tripwire is for most of the data going.
        _mock_players()
        stats = GW1_STATS + "999,m1,90,0.1,0,0,0,0,0,0,0,0,0,0,0,0,0,0\n"
        _mock_gw(1, GW1_MATCHES, stats)

        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                result = await client.get_match_stats(2)

        assert set(result) == {100, 200}
        assert caplog.text == ""

    @respx.mock
    async def test_healthy_files_emit_no_contract_warning(self, tmp_path, caplog):
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=PLAYERSTATS_CSV)
        )
        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                data = await client._fetch_season_data()

        assert any(rows for rows in data.values())
        assert "missing expected column" not in caplog.text
        assert "none could be parsed" not in caplog.text


class TestBlankMeansUnknown:
    """Columns a score depends on read a blank as unknown, never as 0 (#438)."""

    @respx.mock
    async def test_blank_minutes_drops_the_row_rather_than_reading_zero(self, tmp_path):
        # Salah's latest row loses its minutes: the prior would have read a
        # season nobody played and handed him a price prior while saying
        # pedigree. The row drops; Haaland's intact rows survive.
        blanked = PLAYERSTATS_CSV.replace("100,13.5,10,265,2800,", "100,13.5,10,265,,")
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=blanked)
        )
        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            data = await client._fetch_season_data()

        histories = [h for rows in data.values() for h in rows]
        # Salah (code 80201) is gone rather than present with 0 minutes.
        assert 80201 not in {h.element_code for h in histories}
        assert all(h.minutes > 0 for h in histories)
        assert histories

    @respx.mock
    async def test_every_minutes_cell_blank_trips_the_all_rows_skipped_tripwire(
        self, tmp_path, caplog
    ):
        header = "id,now_cost,cost_change_start,total_points,minutes,gw\n"
        blank = header + "100,13.5,10,265,,10\n200,14.0,5,230,,10\n"
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        respx.get(f"{BASE}/{CI_SEASON}/playerstats.csv").mock(
            return_value=Response(200, text=blank)
        )
        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                data = await client._fetch_season_data()

        assert all(rows == [] for rows in data.values())
        assert "none could be parsed" in caplog.text

    def test_minutes_is_part_of_the_playerstats_contract(self):
        # So the header check and the doctor probe catch the column going.
        assert "minutes" in PLAYERSTATS_REQUIRED_COLUMNS

    def test_the_penalty_columns_are_part_of_the_match_stats_contract(self):
        # A match without them is left out of adjusted npxG, so the doctor's
        # per-gameweek probe must report their going rather than read healthy.
        assert {"penalties_scored", "penalties_missed"} <= PLAYERMATCHSTATS_REQUIRED_COLUMNS

    @respx.mock
    async def test_a_non_numeric_penalty_cell_drops_the_row_not_the_gameweek(self, tmp_path):
        stats = (
            "player_id,match_id,minutes_played,xg,penalties_scored,penalties_missed\n"
            "100,m1,90,0.50,nan,0\n"
            "200,m1,90,0.80,0,0\n"
        )
        _mock_players()
        _mock_gw(1, GW1_MATCHES, stats)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(2)

        assert 100 not in result
        assert result[200][0]["penalties_scored"] == 0

    @respx.mock
    async def test_blank_penalty_cells_read_as_unknown(self, tmp_path):
        stats = (
            "player_id,match_id,minutes_played,xg,penalties_scored,penalties_missed\n"
            "100,m1,90,0.50,,\n"
            "200,m1,90,0.80,0,0\n"
        )
        _mock_players()
        _mock_gw(1, GW1_MATCHES, stats)

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            result = await client.get_match_stats(2)

        assert result[100][0]["penalties_scored"] is None
        assert result[100][0]["penalties_missed"] is None
        assert result[200][0]["penalties_scored"] == 0

    @respx.mock
    async def test_every_gameweek_unavailable_is_a_warning_not_a_debug_line(
        self, tmp_path, caplog
    ):
        _mock_players()
        _mock_gw_404(1)
        _mock_gw_404(2)

        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                result = await client.get_match_stats(3)

        assert result == {}
        assert "per-gameweek match files for GW1-2 could not be fetched" in caplog.text
        assert "fpl doctor --providers" in caplog.text

    @respx.mock
    async def test_one_gameweek_loading_keeps_the_fetch_warning_quiet(self, tmp_path, caplog):
        _mock_players()
        _mock_gw(1, GW1_MATCHES, GW1_STATS)
        _mock_gw_404(2)

        with caplog.at_level(logging.WARNING):
            async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
                await client.get_match_stats(3)

        assert "could not be fetched" not in caplog.text


class TestGameweekPoints:
    """Every player's points per gameweek, for the league-season swap measures (#566)."""

    _HEADER = "id,now_cost,total_points,event_points,web_name\n"

    @respx.mock
    async def test_points_are_keyed_by_player_code_and_cover_non_playing_players(self, tmp_path):
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        _mock_gw_routes({
            1: self._HEADER + "100,13.0,12,12,Salah\n200,15.0,0,0,Haaland\n",
            # A double gameweek is one row with both fixtures summed.
            2: self._HEADER + "100,13.1,15,15,Salah\n",
        })

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            points = await client.get_gameweek_points([1, 2])

        assert points == {1: {80201: 12, 206325: 0}, 2: {80201: 15}}

    @respx.mock
    async def test_a_header_only_or_missing_gameweek_is_absent_not_zero(self, tmp_path):
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        _mock_gw_routes({1: self._HEADER + "100,13.0,3,3,Salah\n", 2: self._HEADER})

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            points = await client.get_gameweek_points(range(1, 4))

        assert points == {1: {80201: 3}}

    @respx.mock
    async def test_a_row_the_lookup_cannot_place_is_dropped(self, tmp_path):
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        _mock_gw_routes({1: self._HEADER + "777,5.0,9,9,Newcomer\n100,13.0,2,2,Salah\n"})

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            points = await client.get_gameweek_points([1])

        assert points == {1: {80201: 2}}

    @respx.mock
    async def test_a_file_without_total_points_is_left_out_with_a_warning(self, tmp_path, caplog):
        respx.get(f"{BASE}/{CI_SEASON}/players.csv").mock(
            return_value=Response(200, text=PLAYERS_CSV)
        )
        _mock_gw_routes({1: "id,now_cost\n100,13.0\n"})

        async with CoreInsightsClient(_make_fetcher(tmp_path)) as client:
            with caplog.at_level(logging.WARNING):
                points = await client.get_gameweek_points([1])

        assert points == {}
        assert "total_points" in caplog.text
