"""
PropLine API client.

Usage:
    from propline import PropLine

    client = PropLine("your_api_key")

    # List sports
    sports = client.get_sports()

    # Get today's NBA games
    events = client.get_events("basketball_nba")

    # Get player props for a game
    odds = client.get_odds("basketball_nba", event_id=21, markets=["player_points", "player_rebounds"])

    # Get historical line movement (Hobby+ full, Free redacted)
    history = client.get_odds_history("baseball_mlb", event_id=16, markets=["pitcher_strikeouts"])

    # Get a player's recent resolved prop history (Pro full, Free redacted)
    hist = client.get_player_history("baseball_mlb", "Bryan Woo", market="pitcher_strikeouts")
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx


@dataclass(frozen=True)
class QuotaStatus:
    """Live daily-quota state, parsed from the ``X-Daily-*`` headers the API
    returns on every authenticated response.

    Attributes:
        limit: Your tier's daily request cap.
        used: Requests used today (including the request that produced this).
        remaining: Requests left before the cap.
        reset_epoch: Unix seconds when the quota resets (00:00 UTC — a hard
            reset, not a rolling window).
    """

    limit: int
    used: int
    remaining: int
    reset_epoch: int

    @property
    def reset_at(self) -> datetime:
        """Quota reset time as a timezone-aware UTC datetime."""
        return datetime.fromtimestamp(self.reset_epoch, tz=timezone.utc)


class PropLineError(Exception):
    """Base exception for PropLine API errors.

    Gated and throttled endpoints return a structured ``detail`` object
    (see https://prop-line.com/docs#errors). When present, its fields are
    exposed as attributes so callers can branch on ``error_code`` and
    follow ``upgrade_url`` instead of parsing prose:

    - ``error_code``: stable machine-readable code, e.g. ``"upgrade_required"``,
      ``"daily_limit_exceeded"``, ``"burst_limit_exceeded"``, ``"invalid_api_key"``
    - ``message``: the human-readable sentence (also used as ``str(err)``)
    - ``required_tier``: cheapest tier that unlocks a gated feature
    - ``upgrade_url``: where to unlock it (pre-filled for daily-cap 429s)
    - ``retry_after_seconds``: burst-limit backoff hint
    - ``detail``: the raw value the API returned (dict when structured,
      str on older/plain errors) — unchanged for backwards compatibility
    """

    def __init__(self, status_code: int, detail):
        self.status_code = status_code
        self.detail = detail
        if isinstance(detail, dict):
            self.error_code = detail.get("error")
            self.message = detail.get("message") or str(detail)
            recommended = detail.get("recommended") or {}
            self.upgrade_url = detail.get("upgrade_url") or recommended.get("upgrade_url")
            self.required_tier = detail.get("required_tier")
            self.retry_after_seconds = detail.get("retry_after_seconds")
        else:
            self.error_code = None
            self.message = str(detail)
            self.upgrade_url = None
            self.required_tier = None
            self.retry_after_seconds = None
        super().__init__(f"[{status_code}] {self.message}")


class RateLimitError(PropLineError):
    """Raised when the daily request limit is exceeded."""
    pass


class AuthError(PropLineError):
    """Raised when the API key is missing or invalid."""
    pass


# Streaming origin — a SEPARATE Fly app on its own machines, deliberately
# not derived from base_url. See PropLine.stream().
DEFAULT_WS_URL = "wss://ws.prop-line.com"


class PropLine:
    """
    Client for the PropLine player props API.

    Args:
        api_key: Your PropLine API key. Get one free at https://prop-line.com
        base_url: API base URL (default: https://api.prop-line.com/v1)
        timeout: Request timeout in seconds (default: 15)
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.prop-line.com/v1",
        timeout: float = 15.0,
    ):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        #: Daily-quota state from the most recent API response, or ``None``
        #: before the first request. Updated on every call (including 429s):
        #:     >>> client.get_sports()
        #:     >>> client.last_quota.remaining
        #:     999
        self.last_quota: QuotaStatus | None = None
        self._client = httpx.Client(
            headers={"X-API-Key": api_key},
            timeout=httpx.Timeout(timeout),
        )

    def _capture_quota(self, resp: httpx.Response) -> None:
        """Record the X-Daily-* quota headers when present (absent on
        unauthenticated errors, e.g. an invalid key's 401)."""
        try:
            self.last_quota = QuotaStatus(
                limit=int(resp.headers["X-Daily-Limit"]),
                used=int(resp.headers["X-Daily-Used"]),
                remaining=int(resp.headers["X-Daily-Remaining"]),
                reset_epoch=int(resp.headers["X-Daily-Reset"]),
            )
        except (KeyError, ValueError):
            pass

    def _request(self, method: str, path: str, **kwargs) -> Any:
        resp = self._client.request(method, f"{self.base_url}{path}", **kwargs)
        self._capture_quota(resp)

        if resp.status_code == 401:
            raise AuthError(401, resp.json().get("detail", "Invalid API key"))
        elif resp.status_code == 429:
            raise RateLimitError(429, resp.json().get("detail", "Rate limit exceeded"))
        elif resp.status_code >= 400:
            detail = resp.json().get("detail", resp.text) if resp.text else str(resp.status_code)
            raise PropLineError(resp.status_code, detail)

        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    def get_sports(self) -> list[dict]:
        """
        List all available sports.

        Returns:
            List of sport objects with keys: key, title, active

        Example:
            >>> client.get_sports()
            [{"key": "baseball_mlb", "title": "MLB", "active": True}, ...]
        """
        return self._request("GET", "/sports")

    def get_events(self, sport: str) -> list[dict]:
        """
        List upcoming events for a sport.

        Args:
            sport: Sport key (e.g. "baseball_mlb", "basketball_nba", "hockey_nhl", "football_nfl")

        Returns:
            List of event objects with keys: id, sport_key, home_team, away_team, commence_time.
            Soccer events also carry ``stage`` ("league", "group", "round_of_16",
            "final", ...), ``round`` (its name as text), ``leg`` / ``legs_total``
            (two-legged ties) and ``extra_time_possible``. They fill in about a
            week before kickoff; ``None`` when not known and on other sports.

        Example:
            >>> client.get_events("basketball_nba")
            [{"id": "21", "home_team": "Cleveland Cavaliers", "away_team": "Indiana Pacers", ...}, ...]
        """
        return self._request("GET", f"/sports/{sport}/events")

    def get_odds(
        self,
        sport: str,
        event_id: int | str | None = None,
        markets: list[str] | None = None,
        period: str | list[str] | None = None,
        bookmakers: str | list[str] | None = None,
        include_links: bool = False,
        include_book_ids: bool = False,
        include_depth: bool = False,
        include_restricted: bool = False,
        include_fees: bool = False,
        include_decided: bool = False,
        include_volume: bool = False,
        line_type: str | list[str] | None = None,
    ) -> dict | list[dict]:
        """
        Get current odds. If event_id is provided, returns odds for that event
        (including player props). Otherwise returns bulk odds for all events.

        Args:
            sport: Sport key (e.g. "baseball_mlb")
            event_id: Optional event ID for single-event odds with player props
            bookmakers: Optional bookmaker key(s) to restrict the response to
                (e.g. ``"draftkings"`` or ``["draftkings", "fanduel"]``).
                Omitted = all books. Same parameter name as the-odds-api.
            include_links: When True, each bookmaker block carries a
                ``link`` — that book's public event-page URL (plain
                navigation, no affiliate tagging), so your UI can click
                out from a line to the book. Links ship for Bovada,
                DraftKings, FanDuel, BetMGM, Kalshi, Polymarket and
                Smarkets; other books return ``None``. Maps to the
                the-odds-api-compatible ``includeLinks=true`` query param.
                The same flag also adds ``app_link`` — a mobile app-open
                deep link (opens the book's native app on the fixture,
                app-store fallback otherwise); ProphetX only today, ``None``
                elsewhere.
            include_book_ids: When True, each bookmaker block carries a
                ``book_event_id`` and each outcome a ``book_outcome_id`` —
                that book's OWN identifiers for the event and the priced
                selection. Use these to join PropLine rows onto a book's
                native feed by id instead of matching on team names,
                players and lines. Kalshi ships both (the event ticker
                and the per-contract market ticker, e.g.
                ``KXMLBGAME-26AUG08NYYBOS-NYY``); most other books ship
                an event id. Books without a stable id return ``None``.

                Note a two-sided market can share ONE ``book_outcome_id``
                across both legs — a Kalshi contract is binary, so Over
                and Under are its YES and NO sides. The id identifies the
                contract; the outcome's ``name`` says which side.

                PropLine-specific (``includeBookIds=true``); the-odds-api
                has no equivalent.
            include_depth: When True, every outcome carries ``depth`` — up
                to three order-book levels BEYOND the served price, each
                ``{"price": <American>, "size": <dollars>}``. ``[]`` when
                the book has nothing further or we do not read depth for
                that book (sportsbooks). Omitted from the response unless
                requested. PropLine-specific (``includeDepth=true``).
            include_fees: When True, every outcome of an exchange or
                prediction market (Kalshi, Polymarket, Polymarket US, Novig,
                ProphetX, Matchbook, Smarkets, Betfair Exchange, SX Bet,
                BetDEX) carries ``price_after_fees`` — the American price a
                retail taker actually gets after that venue's published fee
                — and its bookmaker block carries ``fee_rule``. ``price``
                stays gross. PropLine-specific (``includeFees=true``).
            include_decided: When True, a player-prop outcome on a game in
                progress carries ``decided`` ("won" / "lost") when the live
                box score already settles it (Over passed = won, Under
                passed = lost). Lines are flagged, never removed.
                PropLine-specific (``includeDecided=true``).
            include_volume: When True, Kalshi, Polymarket and Novig markets
                carry ``traded_volume`` — how much has traded so far, not
                what you can bet now (that is ``liquidity``). The bookmaker
                block carries ``traded_volume_unit`` ("usd", or "contracts"
                of $1 payout on Kalshi) and ``traded_volume_at``.
                PropLine-specific (``includeVolume=true``).
            line_type: Keep only these line types: ``"main"``,
                ``"alternate"``, ``"milestone"`` (a string or a list).
                ``line_type="main"`` leaves out alternate spreads, totals and
                team totals and N+ rungs, which are most of a full board.
                PropLine-specific.
            include_restricted: When True, PrizePicks projections marked
                over-only also return their Under leg, and every PrizePicks
                outcome carries ``allowed_wager_types`` (``"over"`` or
                ``"under_or_over"``, PrizePicks' own value). By default the
                excluded leg is left out. PropLine-specific
                (``includeRestricted=true``).
            markets: List of market keys to filter by. If omitted, the
                bulk /odds endpoint defaults to ``h2h`` and the per-event
                /odds endpoint defaults to ``h2h,spreads,totals`` —
                game-line markets every book carries across every sport.
                Pass an explicit list to fetch player props (sport-
                specific keys; see below).

                Common markets:
                - Game lines: "h2h", "spreads", "totals" (includes alt lines + team
                  totals — read each market's "team" field to tell a team
                  total from the game total; it is None on the game total).
                  Each market also carries "line_type": "main", "alternate"
                  or "milestone" (an N+ rung)
                - MLB props: "pitcher_strikeouts", "pitcher_outs", "batter_hits",
                  "batter_home_runs", "batter_rbis", "batter_total_bases",
                  "batter_2plus_hits", "batter_2plus_home_runs", "batter_2plus_rbis",
                  "batter_3plus_rbis" (includes alt lines automatically)
                - NBA props: "player_points", "player_rebounds", "player_assists",
                  "player_threes", "player_steals", "player_blocks", "player_turnovers"
                - NHL props: "player_goals", "player_shots_on_goal", "goalie_saves"
                - Soccer props: "anytime_goal_scorer", "first_goal_scorer",
                  "both_teams_to_score", "2plus_goals", "player_assists",
                  "player_cards", "goal_or_assist", "total_corners", "total_cards"

        Returns:
            Single event odds dict (if event_id provided) or list of event odds dicts.
            Each event has a ``bookmakers`` array with one entry per source book
            that carries lines for the requested market — currently ``bovada``,
            ``draftkings``, ``fanduel``, ``pinnacle``, ``unibet``, and
            ``prizepicks`` (coverage varies by sport and market). Iterate this
            array to compare prices across books without making separate
            requests.

            Underdog Fantasy outcomes carry an extra ``payout_multiplier``
            key — a DFS boost/discount factor. Every Underdog outcome
            carries a value (``None`` means the book is not Underdog). A
            standard pick is ``1.0`` (the quoted ``price`` carries the full
            payout); any other float, such as ``1.5`` (boost) or ``0.75``
            (discount), marks a "special". Keep only
            ``payout_multiplier == 1.0`` when comparing DFS lines to
            sportsbook consensus so a scaled payout doesn't read as a
            mispriced edge — filtering on non-null instead would drop every
            Underdog line.

            PrizePicks outcomes carry ``dfs_odds_type`` instead — the
            projection flavor: ``"standard"`` (the true market line),
            ``"goblin"`` (easier line / lower payout) or ``"demon"`` (harder
            line / higher payout); ``None`` for traditional sportsbooks.
            Filter to ``"standard"`` to get PrizePicks's market line —
            goblin/demon variants arrive as their own per-line markets (e.g.
            ``"Points (demon 27.5)"``) so they never overwrite it. PrizePicks
            publishes no numeric multiplier for these. Each goblin/demon
            outcome also carries ``line_gap`` — the signed delta from that
            player+stat's standard line (``point - standard_point``; positive
            on a harder demon line, negative on an easier goblin line; ``None``
            when there's no standard counterpart). Flavor + ``line_gap`` are
            the modelable signals for fitting per-pick payout adjustments.

            Every outcome also carries ``side`` — ``"home"``, ``"away"``,
            ``"draw"`` or ``None`` — which side of the EVENT the leg is on,
            so you never have to match a book's own team spelling. Each
            event carries ``is_outright`` (True for a tournament/outright
            listing with no away side) and, on tennis, ``tournament`` and
            ``tour`` (which competition and tour the match belongs to;
            ``None`` elsewhere). ``get_events`` and ``get_scores`` carry
            ``tournament`` / ``tour`` too.

            Every outcome also carries ``last_change_at`` — PropLine's
            observed timestamp of the last time that outcome's price actually
            changed. Unlike ``book_updated_at`` (the book's own publish-time,
            Bovada-only), ``last_change_at`` is populated for every book,
            including Pinnacle and PrizePicks. Compare it across books in a
            single call to detect repricing lag (e.g. Pinnacle just moved but
            a slower book's ``last_change_at`` is older) without a separate
            ``get_odds_history`` call per event.

            Every player-prop outcome carries ``player_id`` — a stable,
            cross-referenceable league player id for joining the SAME player
            across books WITHOUT name matching: ``"{source}:{league_id}"``
            (``"mlb:592450"`` MLBAM, ``"nba:"``/``"wnba:"`` CDN personId,
            ``"nhl:"`` api-web playerId, ``"espn:8439"`` ESPN athlete id for
            soccer/NFL/NCAAF). A real league id rather than a name-hash, so it
            distinguishes two players with the same name, is stable across
            seasons, and cross-references to the league's own API. Present on
            player-prop markets only (``None`` on game lines and futures),
            unconditional, and also on ``get_event_results``. ``None`` whenever
            we lack a confirmed, unambiguous id — never guessed, because a wrong
            join is worse than a missed one: a sport with no stable-id stats
            feed (tennis/golf/UFC/… — null forever), a player who has never
            graded, a book spelling that diverges from the league's
            ("Elmer Rodríguez" gets the id, "Elmer Rodriguez Cruz" stays
            ``None``), or a name two players share. Coverage warms as games
            grade after launch.

        Example:
            >>> odds = client.get_odds("basketball_nba", event_id=21,
            ...     markets=["player_points", "player_rebounds"])
            >>> for bookmaker in odds["bookmakers"]:
            ...     print(bookmaker["key"])  # bovada, draftkings, fanduel, ...
            ...     for market in bookmaker["markets"]:
            ...         for outcome in market["outcomes"]:
            ...             print(f"  {outcome['description']} {outcome['name']} "
            ...                   f"{outcome['point']} @ {outcome['price']}")
        """
        params = {}
        if markets:
            params["markets"] = ",".join(markets)
        if period is not None:
            params["period"] = period if isinstance(period, str) else ",".join(period)
        if bookmakers:
            params["bookmakers"] = (
                bookmakers if isinstance(bookmakers, str) else ",".join(bookmakers)
            )
        if include_links:
            params["includeLinks"] = "true"
        if include_book_ids:
            params["includeBookIds"] = "true"
        if include_depth:
            params["includeDepth"] = "true"
        if include_restricted:
            params["includeRestricted"] = "true"
        if include_fees:
            params["includeFees"] = "true"
        if include_decided:
            params["includeDecided"] = "true"
        if include_volume:
            params["includeVolume"] = "true"
        if line_type:
            params["line_type"] = (
                line_type if isinstance(line_type, str) else ",".join(line_type)
            )

        if event_id is not None:
            return self._request("GET", f"/sports/{sport}/events/{event_id}/odds", params=params)
        else:
            return self._request("GET", f"/sports/{sport}/odds", params=params)

    def get_markets(self, sport: str, event_id: int | str) -> list[dict]:
        """
        List available market types for a specific event.

        Useful for discovering what props are available before requesting odds.

        Args:
            sport: Sport key (e.g. "baseball_mlb")
            event_id: Event ID

        Returns:
            List of dicts with keys: key (market key), outcomes_count (number of outcomes)

        Example:
            >>> markets = client.get_markets("baseball_mlb", event_id=51)
            >>> for m in markets:
            ...     print(f"{m['key']}: {m['outcomes_count']} outcomes")
            # pitcher_strikeouts: 4 outcomes
            # batter_hits: 36 outcomes
        """
        return self._request("GET", f"/sports/{sport}/events/{event_id}/markets")

    def get_odds_history(
        self,
        sport: str,
        event_id: int | str,
        markets: list[str] | None = None,
        from_: str | None = None,
        to: str | None = None,
        relative_from: str | None = None,
        relative_to: str | None = None,
        interval: str | None = None,
        changes_only: bool = False,
        period: str | list[str] | None = None,
        bookmakers: str | list[str] | None = None,
    ) -> dict:
        """
        Get historical odds movement for an event.

        Hobby+ returns full snapshot history. Free tier returns market
        structure with snapshot counts (redacted=True, snapshots_available=N)
        and an upgrade_url.

        Args:
            sport: Sport key
            event_id: Event ID
            markets: List of market keys to filter by
            from_: ISO timestamp; only include snapshots at or after this time.
                Mutually exclusive with relative_from.
            to: ISO timestamp; only include snapshots at or before this time.
                Mutually exclusive with relative_to.
            relative_from: Offset relative to commence_time, e.g. "-3h", "-30m",
                "-90s". Mutually exclusive with from_.
            relative_to: Offset relative to commence_time, e.g. "-1m" or "0"
                for commence_time itself. Mutually exclusive with to.
            interval: Downsample to one snapshot per bucket. One of "30s",
                "1m", "5m", "15m", "30m", "1h". Last snapshot in each bucket wins.
            changes_only: When True, drop snapshots whose (price, point) match
                the previous one. The opening line is always kept.

        Returns:
            Event dict with markets containing timestamped snapshots showing
            how odds moved over time. Free tier: snapshots array is empty
            but snapshots_available shows how many exist.

        Example:
            >>> # Last 30 minutes of moves before tip, change-only:
            >>> history = client.get_odds_history(
            ...     "baseball_mlb", event_id=16,
            ...     markets=["pitcher_strikeouts"],
            ...     relative_from="-30m", relative_to="0",
            ...     changes_only=True,
            ... )
        """
        params: dict[str, str | bool] = {}
        if markets:
            params["markets"] = ",".join(markets)
        if from_ is not None:
            params["from"] = from_
        if to is not None:
            params["to"] = to
        if relative_from is not None:
            params["relative_from"] = relative_from
        if relative_to is not None:
            params["relative_to"] = relative_to
        if interval is not None:
            params["interval"] = interval
        if changes_only:
            params["changes_only"] = "true"
        if period is not None:
            params["period"] = period if isinstance(period, str) else ",".join(period)
        if bookmakers:
            params["bookmakers"] = (
                bookmakers if isinstance(bookmakers, str) else ",".join(bookmakers)
            )

        return self._request(
            "GET", f"/sports/{sport}/events/{event_id}/odds/history", params=params
        )

    def get_odds_closing(
        self,
        sport: str,
        event_id: int | str,
        markets: list[str] | None = None,
        period: str | list[str] | None = None,
        bookmakers: str | list[str] | None = None,
        opening_window: int | str | None = None,
    ) -> dict:
        """
        Get the opening and closing line per (book, market, outcome).

        Closing is the last snapshot at or before commence_time
        (``price`` / ``point`` / ``closing_at``); opening is the first
        snapshot PropLine holds for the outcome, however far before kickoff
        the book posted it (``opening_price`` / ``opening_point`` /
        ``opening_at``). Together they replace the
        "fetch full history → grep for the first and last pre-game rows"
        pattern with one call.

        Compare the *points* as well as the prices: on spreads and totals
        the number moves as much as the price (6.5 → 7.0), so a price-only
        comparison mis-measures those markets.

        ``opening_age_seconds`` is how long before kickoff the opener was
        recorded. The archive starts April 2026, so for a book/sport
        PropLine began polling after a line was posted, ``opening_*`` means
        *first observed by us* rather than the book's true open — a value
        in minutes rather than hours is the tell.

        Hobby+ tiers get full data; free tier sees market structure with
        ``redacted=True`` and an ``upgrade_url``.

        Args:
            sport: Sport key
            event_id: Event ID
            markets: List of market keys to filter by
                (default: h2h,spreads,totals)
            opening_window: Limit the opening lookback to this many days
                before kickoff (1-3650), or ``"all"`` (the default).
                ``14`` matches the resolved-props export's opening columns.

        Returns:
            Event dict with one row per outcome carrying its closing
            ``price`` / ``point`` / ``closing_at`` and its
            ``opening_price`` / ``opening_point`` / ``opening_at``.

        Example:
            >>> closing = client.get_odds_closing(
            ...     "baseball_mlb", event_id=5885,
            ...     markets=["pitcher_strikeouts"],
            ... )
            >>> for book in closing["bookmakers"]:
            ...     for m in book["markets"]:
            ...         for o in m["outcomes"]:
            ...             print(book["key"], o["description"], o["name"],
            ...                   o["opening_price"], "@", o["opening_point"],
            ...                   "->", o["price"], "@", o["point"])
        """
        params: dict[str, str] = {}
        if markets:
            params["markets"] = ",".join(markets)
        if period is not None:
            params["period"] = period if isinstance(period, str) else ",".join(period)
        if bookmakers:
            params["bookmakers"] = (
                bookmakers if isinstance(bookmakers, str) else ",".join(bookmakers)
            )
        if opening_window is not None:
            params["opening_window"] = str(opening_window)

        return self._request(
            "GET", f"/sports/{sport}/events/{event_id}/odds/closing", params=params
        )

    def get_depth_history(
        self,
        sport: str,
        event_id: int | str,
        markets: list[str] | None = None,
        bookmakers: str | list[str] | None = None,
        from_: str | None = None,
        to: str | None = None,
        interval: str | None = None,
        period: str | list[str] | None = None,
        limit: int | None = None,
    ) -> dict:
        """
        Order-book depth history for one event on the exchanges (Kalshi,
        Polymarket, Polymarket US, ProphetX): every recorded change of an
        outcome's best price, takeable size (``liquidity``, dollars) and the
        levels beyond it (``depth``). Recorded from 2026-11-10. Hobby+.

        Args:
            sport: Sport key
            event_id: Event ID
            markets: Market keys (default: h2h,spreads,totals)
            bookmakers: Book keys (default: the four exchanges)
            from_: ISO timestamp; states at or after. Pass the response's
                ``next_from`` here to get the next page.
            to: ISO timestamp; states at or before
            interval: Keep the last state per outcome per bucket
                ("30s", "1m", "5m", "15m", "30m", "1h")
            period: Game-period filter
            limit: States per page (default 5000, max 20000)

        Example:
            >>> page = client.get_depth_history("football_nfl", 24859,
            ...                                 bookmakers=["kalshi"])
            >>> while True:
            ...     for book in page["bookmakers"]:
            ...         for m in book["markets"]:
            ...             for o in m["outcomes"]:
            ...                 for s in o["snapshots"]:
            ...                     print(s["recorded_at"], s["price"], s["liquidity"])
            ...     if not page["next_from"]:
            ...         break
            ...     page = client.get_depth_history("football_nfl", 24859,
            ...                                     bookmakers=["kalshi"],
            ...                                     from_=page["next_from"])
        """
        params: dict[str, str] = {}
        if markets:
            params["markets"] = ",".join(markets)
        if bookmakers:
            params["bookmakers"] = (
                bookmakers if isinstance(bookmakers, str) else ",".join(bookmakers)
            )
        if from_:
            params["from"] = from_
        if to:
            params["to"] = to
        if interval:
            params["interval"] = interval
        if period is not None:
            params["period"] = period if isinstance(period, str) else ",".join(period)
        if limit is not None:
            params["limit"] = str(limit)
        return self._request(
            "GET", f"/sports/{sport}/events/{event_id}/odds/depth/history",
            params=params,
        )

    def get_scores(
        self,
        sport: str,
        days_from: int = 3,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[dict]:
        """
        Get game scores and status for recent events, or any past range.

        Args:
            sport: Sport key (e.g. "baseball_mlb")
            days_from: Number of days back to include (default: 3, max 30)
            date_from: First day, YYYY-MM-DD (UTC). Reads past seasons
                (college football back to 2016). Overrides days_from.
            date_to: Last day, YYYY-MM-DD (UTC), inclusive. At most 31 days
                per call with date_from.

        Returns:
            List of score dicts with keys: id, sport_key, home_team, away_team,
            commence_time, status (upcoming/in_progress/final), home_score, away_score.
            Soccer rows also carry the stage fields of ``get_events`` plus
            ``went_to_extra_time``, ``went_to_penalties``,
            ``regulation_home_score`` and ``regulation_away_score`` (the score
            after 90 minutes, which books settle on).

        Example:
            >>> scores = client.get_scores("baseball_mlb")
            >>> for game in scores:
            ...     if game["status"] == "final":
            ...         print(f"{game['away_team']} {game['away_score']}, "
            ...               f"{game['home_team']} {game['home_score']}")
        """
        params: dict = {"days_from": days_from}
        if date_from:
            params["date_from"] = date_from
        if date_to:
            params["date_to"] = date_to
        return self._request("GET", f"/sports/{sport}/scores", params=params)

    def get_teams(self, sport: str, search: str | None = None) -> dict:
        """
        Team list (free tier): every team with ``team_key`` (same as
        ``home_team_key`` on events), ``name``, ``team_id`` (same as
        ``home_team_id``) and ``logo_url``.

        Args:
            sport: Sport key, e.g. "basketball_ncaab" or "football_ncaaf".
            search: Optional name or key fragment.

        Returns:
            Dict with sport, count and teams.

        Example:
            >>> teams = client.get_teams("basketball_ncaab")
        """
        params: dict = {}
        if search:
            params["search"] = search
        return self._request("GET", f"/sports/{sport}/teams", params=params)

    def get_standings(self, sport: str, season: str | None = None) -> dict:
        """
        League standings (free tier): record, seed, points for / against,
        home and road records and streak per team, with the same
        ``team_key`` and ``team_id`` events carry.

        Args:
            sport: Sport key, e.g. "football_nfl" or "soccer_epl".
            season: "2026" or "2026-27". Omit for the current season.

        Returns:
            Dict with sport, season, updated_at, count and teams.

        Example:
            >>> table = client.get_standings("basketball_nba")
        """
        params: dict = {}
        if season:
            params["season"] = season
        return self._request("GET", f"/sports/{sport}/standings", params=params)

    def get_player_season_stats(
        self,
        sport: str,
        player_name: str,
        season: str | None = None,
        season_type: str | None = None,
        opponent: str | None = None,
        last: int | None = None,
    ) -> dict:
        """
        One player's season (free tier): per-game averages, totals, real
        season rates (fg_pct, ops, era, ...) and home / away / last-5 /
        last-10 splits.

        Args:
            sport: Sport key, e.g. "basketball_nba".
            player_name: Player name or player_id.
            season: "2026" or "2026-27". Omit for the latest season played.
            season_type: "regular" (default), "preseason", "play_in" or
                "postseason".
            opponent: Only games against this team.
            last: Only the most recent N games (max 100).

        Example:
            >>> s = client.get_player_season_stats("basketball_nba", "LeBron James")
            >>> s["averages"]["points"], s["rates"]["fg_pct"]
        """
        params: dict = {}
        if season:
            params["season"] = season
        if season_type:
            params["season_type"] = season_type
        if opponent:
            params["opponent"] = opponent
        if last:
            params["last"] = last
        return self._request(
            "GET",
            f"/sports/{sport}/players/{quote(player_name, safe='')}/season-stats",
            params=params,
        )

    def get_dfs_payouts(
        self,
        platform: str = "prizepicks",
        leg_win_prob: float | None = None,
    ) -> dict:
        """
        Get the PrizePicks Power/Flex payout schedule + per-leg breakeven.

        Returns the entry payout schedule for 2-6 legs of each play type
        (power = all legs must hit; flex = partial payouts) plus the per-leg
        win probability needed to break even on each.

        Args:
            platform: DFS platform. Only "prizepicks" is available today.
            leg_win_prob: Optional assumed per-leg win probability in [0, 1].
                When supplied, each play also carries ``expected_return``
                (per $1 staked) and ``is_plus_ev`` at that rate.

        Returns:
            Dict with keys: ``platform``, ``leg_win_prob``, ``disclaimer``,
            and ``plays`` (a list of {play_type, legs, all_correct_multiplier,
            payouts, breakeven_leg_win_prob[, expected_return, is_plus_ev]}).

        Note:
            These are PrizePicks's *standard* published payouts. demon/goblin
            picks adjust an entry's payout per-pick and are NOT in PrizePicks's
            feed, so they are not reflected here. Breakeven assumes independent
            legs. See the ``disclaimer`` field on the response.

        Example:
            >>> tbl = client.get_dfs_payouts(leg_win_prob=0.58)
            >>> for play in tbl["plays"]:
            ...     print(play["play_type"], play["legs"],
            ...           "breakeven", play["breakeven_leg_win_prob"])
        """
        params: dict = {"platform": platform}
        if leg_win_prob is not None:
            params["leg_win_prob"] = leg_win_prob
        return self._request("GET", "/dfs/payouts", params=params)

    def get_mlb_grand_salami(
        self,
        date: str | None = None,
    ) -> dict:
        """
        Get the synthetic MLB Grand Salami for a given US Eastern date — total
        runs scored across every MLB game on the slate, plus each book's
        implied Grand Salami line (median of per-game primary totals
        across our MLB books).

        No retail sportsbook quotes this as a single market, so historical
        cross-book Grand Salami data isn't available elsewhere.

        Args:
            date: YYYY-MM-DD UTC date. Defaults to today (UTC).

        Returns:
            Dict with: sport_key, date, games_total, games_completed,
            games_in_progress, games_upcoming, actual_total_runs (null
            until at least one game completes), bookmakers (list of
            {key, title, games_priced, line, result}). `result` is
            'over' / 'under' / 'push' once the slate has cleared, null
            until then.

        Example:
            >>> gs = client.get_mlb_grand_salami(date="2026-05-21")
            >>> print(f"Actual total runs: {gs['actual_total_runs']}")
            >>> for book in gs["bookmakers"]:
            ...     print(f"{book['title']}: line={book['line']} → {book['result']}")
        """
        params = {}
        if date:
            params["date"] = date
        return self._request(
            "GET", "/sports/baseball_mlb/grand-salami", params=params
        )

    def get_nhl_daily_goals_total(
        self,
        date: str | None = None,
    ) -> dict:
        """
        Get the synthetic NHL Daily Goals Total for a given US Eastern date —
        total goals scored across every NHL game on the slate (incl.
        OT/SO), plus each book's implied Daily Goals Total line (median
        of per-game primary totals across our NHL books).

        Hockey's equivalent of the MLB Grand Salami. No retail sportsbook
        quotes this as a single market, so historical cross-book data
        isn't available elsewhere.

        Args:
            date: YYYY-MM-DD UTC date. Defaults to today (UTC).

        Returns:
            Dict with: sport_key, date, games_total, games_completed,
            games_in_progress, games_upcoming, actual_total_goals (null
            until at least one game completes), bookmakers (list of
            {key, title, games_priced, line, result}). `result` is
            'over' / 'under' / 'push' once the slate has cleared, null
            until then.

        Example:
            >>> dgt = client.get_nhl_daily_goals_total(date="2026-05-24")
            >>> print(f"Actual total goals: {dgt['actual_total_goals']}")
            >>> for book in dgt["bookmakers"]:
            ...     print(f"{book['title']}: line={book['line']} → {book['result']}")
        """
        params = {}
        if date:
            params["date"] = date
        return self._request(
            "GET", "/sports/hockey_nhl/daily-goals-total", params=params
        )

    def get_stats(
        self,
        sport: str,
        event_id: int | str,
        stat_type: list[str] | None = None,
    ) -> dict:
        """
        Get actual player/team stats from box scores (book-agnostic).

        Returns raw stat values that can be used to resolve props against
        any sportsbook's lines — not tied to any specific book.

        Live during games for major US sports (MLB + WNBA now; NFL, NCAAF,
        NBA, NHL at season start): while the event's status is
        "in_progress", stats refresh roughly every 90 seconds with
        cumulative in-game values — treat them as partial until status
        flips to "final". Other sports populate stats at game completion.

        Args:
            sport: Sport key (e.g. "soccer_epl", "baseball_mlb")
            event_id: Event ID
            stat_type: Optional list of stat types to filter by.
                Common types:
                - MLB: "strikeouts", "hits", "home_runs", "total_bases", "rbis"
                - NBA: "points", "rebounds", "assists", "threes", "steals"
                - NHL: "goals", "shots_on_goal", "saves"
                - Soccer: "goals", "assists", "shots_on_target", "corners", "cards"

        Returns:
            Event dict with status, scores, and a stats array. Each stat has:
            player_name, team_abbr, stat_type, stat_value.

        Example:
            >>> stats = client.get_stats("soccer_epl", event_id=1147)
            >>> for s in stats["stats"]:
            ...     if s["stat_type"] == "goals" and s["stat_value"] > 0:
            ...         print(f"{s['player_name']}: {s['stat_value']} goals")
        """
        params = {}
        if stat_type:
            params["stat_type"] = ",".join(stat_type)

        return self._request(
            "GET", f"/sports/{sport}/events/{event_id}/stats", params=params
        )

    def get_context(
        self,
        sport: str,
        event_id: int | str,
    ) -> dict:
        """
        Get game context — the conditions a prop settles under.

        For MLB: probable starting pitchers and their throwing hand
        (``home_probable_pitcher_hand`` / ``away_probable_pitcher_hand`` —
        "L"/"R"/"S", the platoon-split context behind every batter prop), a
        confirmed-lineup flag, the home-plate umpire, and first-pitch weather
        (temperature, wind, precipitation, conditions) for outdoor / open-roof
        venues. For NFL & NCAAF: the venue and kickoff weather (the
        pitcher/umpire/lineup fields are ``None`` for football). Indoor
        or domed venues return ``weather=None`` with ``is_indoor=True``.
        The same context is embedded in :meth:`get_results`, so every
        graded prop carries the conditions it settled against — unique to
        PropLine. Free tier.

        Args:
            sport: Sport key (e.g. "baseball_mlb")
            event_id: Event ID

        Returns:
            A context dict: event_id, sport_key, home_team, away_team,
            commence_time, venue, roof_type, is_indoor,
            home_probable_pitcher, away_probable_pitcher,
            home_probable_pitcher_hand, away_probable_pitcher_hand,
            lineup_confirmed, home_plate_umpire, weather, updated_at.

        Raises:
            PropLineError: 404 when no context is on file for the event yet
            (before the context loop reaches it, or for sports without a
            context source).

        Example:
            >>> ctx = client.get_context("baseball_mlb", event_id=37464)
            >>> print(ctx["home_probable_pitcher"], "vs", ctx["away_probable_pitcher"])
            >>> if ctx["weather"]:
            ...     w = ctx["weather"]
            ...     print(f"{w['temperature_f']}F, wind {w['wind_speed_mph']}mph {w['wind_direction']}")
        """
        return self._request(
            "GET", f"/sports/{sport}/events/{event_id}/context"
        )

    def get_movement(
        self,
        sport: str,
        event_id: int | str,
        markets: list[str] | None = None,
        period: str | None = None,
        bookmakers: str | list[str] | None = None,
        since: str | None = None,
        include_book_ids: bool = False,
    ) -> dict:
        """
        Get line movement + steam detection from the snapshot tick history.

        For each (book, market, outcome) returns the opening line, the latest
        line, the signed implied-probability shift (positive = the book
        shortened the outcome / money moved toward it), the point shift, and
        a direction. The top-level ``steam`` array flags outcomes that
        multiple books moved in the same direction — the sharp-money signal,
        computed across every book PropLine polls. Unique to PropLine
        (pull-only APIs can't produce it). Hobby+ full; free tier redacted.

        Args:
            sport: Sport key (e.g. "baseball_mlb")
            event_id: Event ID
            markets: Optional list of market keys (default h2h, spreads, totals)
            period: Optional game-period filter ("q1", "h1", "p1", "f5", "all")
            since: Measure movement from this moment instead of from each
                line's first quote. ISO-8601 timestamp or a negative offset
                from now (``"-6h"``, ``"-30m"``, ``"-2d"``). Each outcome's
                opening is the price it held at ``since`` (or its first
                quote after), so steam covers only moves in the window.
            include_book_ids: When True, each outcome carries
                ``book_outcome_id`` — the book's own selection id (see
                ``get_odds``). ``outcome_id`` (PropLine's id, the same one
                webhooks carry) is always present.

        Returns:
            A dict with ``bookmakers`` (per-book/market/outcome movement) and
            ``steam`` (detected steam moves with ``steam_score``; each carries
            ``team`` for a team total plus ``open_point`` / ``latest_point``). When a book
            moves the line itself, that outcome's ``prob_shift`` is null and
            ``direction`` is ``"line_moved"`` (excluded from the steam signal).

        Example:
            >>> mv = client.get_movement("baseball_mlb", 37464)
            >>> for s in mv["steam"]:
            ...     print(f"{s['name']} {s['consensus_direction']} "
            ...           f"({s['books_moved']}/{s['books_quoting']} books, "
            ...           f"score {s['steam_score']})")
        """
        params: dict[str, str] = {}
        if markets:
            params["markets"] = ",".join(markets)
        if period:
            params["period"] = period
        if bookmakers:
            params["bookmakers"] = (
                bookmakers if isinstance(bookmakers, str) else ",".join(bookmakers)
            )
        if since:
            params["since"] = since
        if include_book_ids:
            params["includeBookIds"] = "true"

        return self._request(
            "GET", f"/sports/{sport}/events/{event_id}/movement", params=params
        )

    def get_results(
        self,
        sport: str,
        event_id: int | str,
        markets: list[str] | None = None,
        bookmakers: list[str] | str | None = None,
    ) -> dict:
        """
        Get resolved prop outcomes with actual player stats.

        Hobby+ returns full resolution data. Free tier gets a 403 with an
        upgrade message.

        Args:
            sport: Sport key
            event_id: Event ID
            markets: Optional list of market keys to filter by
            bookmakers: Optional book key(s) to restrict the response to
                (omitted = all books). An unfiltered MLB game can run several
                MB, so pass one book when that is all you need.

        Returns:
            Event dict with status, scores, and markets containing resolved
            outcomes. Pro: resolution, actual_value, resolved_at populated.
            Free: those fields are null with redacted=True.

        Example:
            >>> results = client.get_results("baseball_mlb", event_id=16,
            ...     markets=["pitcher_strikeouts", "batter_hits"])
            >>> print(f"{results['away_team']} {results['away_score']}, "
            ...       f"{results['home_team']} {results['home_score']}")
            >>> for market in results["markets"]:
            ...     for outcome in market["outcomes"]:
            ...         print(f"{outcome['description']} {outcome['name']} "
            ...               f"{outcome['point']}: {outcome['resolution']} "
            ...               f"(actual: {outcome['actual_value']})")
        """
        params = {}
        if markets:
            params["markets"] = ",".join(markets)
        if bookmakers:
            params["bookmakers"] = (
                bookmakers if isinstance(bookmakers, str) else ",".join(bookmakers)
            )

        return self._request(
            "GET", f"/sports/{sport}/events/{event_id}/results", params=params
        )

    def search_players(
        self,
        sport: str,
        search: str,
        limit: int | None = None,
    ) -> dict:
        """
        Search players by name fragment and get their stable ``player_id``.

        Free tier. Use the returned ``player_id`` (e.g. ``"mlb:677951"``) in
        place of a name in :meth:`get_player_history` and
        :meth:`get_player_trends` to avoid name-spelling ambiguity.

        Args:
            sport: Sport key (e.g. "baseball_mlb").
            search: Name fragment to match (e.g. "judge").
            limit: Max players to return (1-100). Server default 25.

        Returns:
            Dict with keys: sport_key, search, players.
            Each player: player_id, name, known_names (every spelling the
            books use for this player).

        Example:
            >>> res = client.search_players("baseball_mlb", "judge")
            >>> for p in res["players"]:
            ...     print(p["player_id"], p["name"], p["known_names"])
        """
        params: dict[str, Any] = {"search": search}
        if limit is not None:
            params["limit"] = limit

        return self._request(
            "GET",
            f"/sports/{sport}/players",
            params=params,
        )

    def get_player_history(
        self,
        sport: str,
        player_name: str,
        market: str,
        bookmaker: str | None = None,
        limit: int = 20,
        main_line_only: bool | None = None,
    ) -> dict:
        """
        Get a player's recent resolved prop history for a given market.

        One entry per (event, bookmaker) pair with line + Over/Under prices
        + resolution + actual value. Use this to answer "did X go over/under
        in their last N games?" without reconstructing it from raw outcomes.

        Hobby+ returns full data. Free tier returns event structure with
        resolution/actual_value/prices nulled and ``redacted=True``.

        Args:
            sport: Sport key (e.g. "baseball_mlb").
            player_name: Player's name, or a ``player_id`` like
                ``"mlb:677951"`` (see :meth:`search_players`). Names are a
                case-insensitive prefix match — "Bryan Woo" and "bryan woo"
                both work, and team suffixes like "(SEA)" in the outcome
                description are tolerated.
            market: Market key (e.g. "pitcher_strikeouts", "player_points").
            bookmaker: Optional single-book filter (e.g. "draftkings"). If
                omitted, returns entries across every book that quoted lines.
            limit: Max entries to return (1-100). Default 20.
            main_line_only: When True, return only each book's main line
                (entries with ``is_main_line=True``), dropping alt-ladder
                rungs. Omitted keeps every line.

        Returns:
            Dict with keys: player_name, player_id (str or None), sport_key,
            market, entries, upgrade_url.
            Each entry: event_id, commence_time, home_team, away_team,
            bookmaker, bookmaker_title, line, over_price, under_price,
            actual_value, over_result, under_result, resolved_at,
            is_main_line, line_moved_in_play, redacted.

        Example:
            >>> hist = client.get_player_history("baseball_mlb", "Bryan Woo",
            ...     market="pitcher_strikeouts", limit=10)
            >>> for e in hist["entries"]:
            ...     print(f"{e['commence_time'][:10]} {e['bookmaker']}: "
            ...           f"line {e['line']}, actual {e['actual_value']} "
            ...           f"-> Over {e['over_result']}")
        """
        params: dict[str, Any] = {"market": market, "limit": limit}
        if bookmaker:
            params["bookmaker"] = bookmaker
        if main_line_only is not None:
            params["main_line_only"] = "true" if main_line_only else "false"

        return self._request(
            "GET",
            f"/sports/{sport}/players/{player_name}/history",
            params=params,
        )

    def get_player_games(
        self,
        sport: str,
        player_name: str,
        limit: int = 20,
        opponent: str | None = None,
        stat_type: str | list[str] | None = None,
    ) -> dict:
        """
        Get a player's game log — recent games with every raw box-score stat.

        One call replaces one request per event, so you can build L5/L10/L20,
        season splits, charts and head-to-head from the raw rows. Free tier.

        This reads the RAW-STATS archive, not graded-prop history. It covers
        every game with a box score on file, including games no sportsbook
        posted a market on — so a "last 10 games" window here is genuinely the
        last 10 games, whereas one built from :meth:`get_player_history` or
        :meth:`get_player_trends` silently skips unpriced games. It carries no
        line, price or grade; use :meth:`get_player_trends` for hit rates
        against a posted line.

        Args:
            sport: Sport key (e.g. "baseball_mlb").
            player_name: Player's name — case-insensitive prefix match, and
                accent-insensitive ("Jose Ramirez" finds "José Ramírez") — or
                a stable ``player_id`` (e.g. ``"mlb:677951"``), which skips
                name matching entirely.
            limit: Games to return, 1-100 (default 20).
            opponent: Optional head-to-head filter. Accepts a full name,
                nickname or abbreviation ("Boston Red Sox", "Red Sox", "BOS").
                The limit applies AFTER this filter, so opponent="BOS" with
                limit=10 gives the last 10 meetings rather than the Boston
                games among the last 10 games. Not capped to the current
                season — it reaches as far back as the archive holds.
            stat_type: Optional stat name or list of names to narrow the
                response; omit for all. The vocabulary is per-sport (see
                https://prop-line.com/docs#stats).

        Returns:
            Dict with keys: player_name, player_id, sport_key, opponent,
            games. ``player_id`` is the stable cross-book id (None when the
            player has none yet). Each game: event_id, commence_time, status, home_team, away_team,
            home_score, away_score, team_abbr, player_team, opponent, is_home,
            and ``stats`` — a flat map of stat name to value.

            ``player_team`` / ``opponent`` / ``is_home`` are None when the
            player's side can't be identified from the box score's team
            abbreviation, and always for individual sports (tennis, golf, UFC)
            which have no home side. They are left None rather than guessed —
            a wrong home/away flag would corrupt every split built on it.

        Example:
            >>> log = client.get_player_games("baseball_mlb", "Aaron Judge", limit=10)
            >>> hits = [g["stats"].get("hits", 0) for g in log["games"]]
            >>> print(f"L10 hits: {sum(hits)}")
            >>> h2h = client.get_player_games(
            ...     "baseball_mlb", "Aaron Judge", limit=5, opponent="BOS")
        """
        params: dict[str, Any] = {"limit": limit}
        if opponent:
            params["opponent"] = opponent
        if stat_type:
            params["stat_type"] = (
                stat_type if isinstance(stat_type, str) else ",".join(stat_type)
            )
        return self._request(
            "GET",
            f"/sports/{sport}/players/{player_name}/games",
            params=params,
        )

    def get_player_trends(
        self,
        sport: str,
        player_name: str,
        market: str | None = None,
        dfs_odds_type: str | None = None,
    ) -> dict:
        """
        Get a player's hit-rate trends across recent graded games.

        For each market, returns rolling Over/Under splits over the last
        5/10/20/50 games, the current streak, the most recent line + actual
        value, and the average actual stat. Use this to answer "how often
        has X gone over their line lately?" without reconstructing it from
        raw resolved history.

        Paid tier returns full data. Free tier returns each market with only
        ``market`` + ``games_graded`` and ``redacted=True``.

        Args:
            sport: Sport key (e.g. "baseball_mlb").
            player_name: Player's name, or a ``player_id`` like
                ``"mlb:592450"`` (see :meth:`search_players`). Names are a
                case-insensitive prefix match — "Aaron Judge" and
                "aaron judge" both work, and team suffixes like "(NYY)" in
                the outcome description are tolerated.
            market: Optional market key (e.g. "batter_total_bases",
                "player_points"). If omitted, returns trends for every market
                the player has graded games in.
            dfs_odds_type: Optional PrizePicks pick-em flavor — "standard",
                "goblin", or "demon". When set, the trend is computed against
                that flavor's PrizePicks line only (e.g. compare a player's
                goblin-line hit-rate against his standard-line trend). Omitted
                gives the default cross-book behavior. Flavor tagging began
                2026-06-16, so per-flavor trends only have depth from then on.

        Returns:
            Dict with keys: player_name, player_id (str or None), sport_key,
            dfs_odds_type (echo of the filter, or None), markets, upgrade_url.
            Each market entry: market, games_graded, reference_bookmaker,
            reference_bookmaker_title, recent_line, avg_actual, last_5,
            last_10, last_20, last_50, current_streak, last_game, redacted.
            Each window (last_N) — possibly null when too few games exist —
            has: window, games, over, under, push, over_pct.

        Example:
            >>> trends = client.get_player_trends("baseball_mlb", "Aaron Judge",
            ...     market="batter_total_bases")
            >>> for m in trends["markets"]:
            ...     l10 = m["last_10"]
            ...     print(f"{m['market']}: line {m['recent_line']}, "
            ...           f"L10 {l10['over']}-{l10['under']} "
            ...           f"({l10['over_pct']}% over)")
        """
        params: dict[str, Any] = {}
        if market:
            params["market"] = market
        if dfs_odds_type:
            params["dfs_odds_type"] = dfs_odds_type

        return self._request(
            "GET",
            f"/sports/{sport}/players/{player_name}/trends",
            params=params,
        )

    def get_futures(
        self,
        sport: str,
        bookmakers: str | list[str] | None = None,
    ) -> list[dict]:
        """
        List futures markets for a sport — championship winner, MVP,
        division winner, season win totals, etc. Each row is one (futures
        event, book, market) with every team or player priced. Free tier;
        aggregated across each book's futures feed (Bovada, FanDuel,
        DraftKings, and Pinnacle).

        Args:
            sport: Sport key (e.g. "baseball_mlb", "basketball_nba").
            bookmakers: Optional bookmaker key(s) to restrict the per-book
                market rows to those books (the-odds-api-compatible; omitted
                = all books, unknown keys match nothing). A futures event
                left with no matching market is dropped. Accepts a
                comma-separated string or a list of keys.

        Returns:
            List of futures events. Each event: id, sport_key, title,
            commence_time, markets. Each market: key (slugified
            description like "world_series_winner"), description,
            bookmaker, bookmaker_title, last_update, book_updated_at,
            outcomes. Each outcome: name, price, price_decimal.

        Example:
            >>> futures = client.get_futures("baseball_mlb")
            >>> for event in futures:
            ...     print(f"{event['title']} @ {event['commence_time']}")
            ...     for m in event["markets"]:
            ...         top3 = sorted(m["outcomes"], key=lambda o: o["price"])[:3]
            ...         for o in top3:
            ...             print(f"  {o['name']:<25} {o['price']:+}")
        """
        params = {}
        if bookmakers:
            params["bookmakers"] = (
                bookmakers if isinstance(bookmakers, str) else ",".join(bookmakers)
            )
        return self._request("GET", f"/sports/{sport}/futures", params=params)

    def get_event_ev(
        self,
        sport: str,
        event_id: int | str,
        markets: str | list[str] | None = None,
        bookmakers: str | list[str] | None = None,
        devig: str | None = None,
        fair_source: str | list[str] | None = None,
        max_age: int | None = None,
    ) -> dict:
        """
        Cross-book +EV analysis for a single event.

        Groups every outcome by (market, player, line) across the books we
        carry, derives a no-vig fair line from a sharp anchor, and computes
        EV% for every other book's price at the same line. Outcomes are
        sorted with +EV plays floated to the top of each line group.

        The anchor is chosen PER LINE, in the order pinnacle -> polymarket
        -> kalshi -> bovada, and the line's ``fair_source`` always names the
        one used (``fair_source_default`` carries the order). One response
        routinely mixes several anchors, so read ``fair_source`` per line
        rather than assuming Pinnacle anchored all of them.

        PrizePicks is excluded — its synthetic +100/+100 prices aren't
        payout odds. Lines without sharp-anchor coverage on this event are
        dropped from the response.

        Hobby+ returns the full +EV math; Free gets the price grid with
        EV fields nulled (redacted=True).

        Args:
            sport: Sport key (e.g. "baseball_mlb").
            event_id: Event ID (int or string).
            markets: Optional comma-separated string or list of market keys
                to evaluate (e.g. ["pitcher_strikeouts", "batter_hits"]).
                Omit to evaluate every market on the event.
            bookmakers: Optional bookmaker key(s) to restrict the returned
                prices to (e.g. ["draftkings", "fanduel"]) — shop only the
                books you hold accounts at. This narrows the PRICES, never
                the fair-line anchor: ``bookmakers="draftkings"`` still
                returns DraftKings EV% measured against Pinnacle. Lines
                where none of your books quote a price are omitted.
            devig: How the anchor's vig is removed before the fair line is
                derived. ``"multiplicative"`` (the default when omitted)
                divides each implied probability by the booksum;
                ``"shin"`` solves Shin's insider-trading model, which loads
                the overround onto the longshot and corrects the
                favourite-longshot bias — negligible on a -110/-110 total,
                material on a +600 anytime scorer. The response echoes the
                method as ``devig_method``.
            fair_source: Optional anchor override — one book or a list
                (comma-joined) tried IN ORDER per line, from
                ``pinnacle``, ``polymarket``, ``kalshi``, ``bovada``,
                ``smarkets``. A line none of them anchors is dropped. Any
                other value is a 400. Omit for the default order.
                The single value ``"consensus"`` (cannot be combined with
                book names) uses the median no-vig probability across every
                book quoting a clean, fresh two-sided market (3+ books;
                BetOnline/LowVig and BetRivers/Unibet count once); the books
                used are listed in each line's ``fair_books``. Opt-in, not a
                proven better anchor.
            max_age: Optional, seconds (>= 0). Drops quoted prices the book
                has not delivered within that many seconds. The fair line
                is unaffected.

        Returns:
            Dict with keys: id, sport_key, home_team, away_team,
            commence_time, fair_source_default, lines.
            Each line: market_key, description, point, fair_source,
            fair_probs, fair_books (book keys used for a consensus fair
            line, else None), outcomes. Each outcome: book, book_title,
            name, price, ev_pct, is_plus_ev, last_update (ISO time the book
            last delivered the market, or None).

        Example:
            >>> ev = client.get_event_ev("baseball_mlb", 12345)
            >>> for line in ev["lines"]:
            ...     plus = [o for o in line["outcomes"] if o["is_plus_ev"]]
            ...     if plus:
            ...         print(f"{line['market_key']} {line['description']} "
            ...               f"{line['point']}: {len(plus)} +EV plays")
        """
        params: dict[str, Any] = {}
        if markets:
            params["markets"] = (
                ",".join(markets) if isinstance(markets, list) else markets
            )
        if bookmakers:
            params["bookmakers"] = (
                bookmakers if isinstance(bookmakers, str) else ",".join(bookmakers)
            )
        if devig:
            params["devig"] = devig
        if fair_source:
            params["fair_source"] = (
                fair_source if isinstance(fair_source, str) else ",".join(fair_source)
            )
        if max_age is not None:
            params["max_age"] = max_age
        return self._request(
            "GET",
            f"/sports/{sport}/events/{event_id}/ev",
            params=params,
        )

    def get_event_projections(
        self,
        sport: str,
        event_id: int | str,
        markets: str | list[str] | None = None,
    ) -> dict:
        """
        Market-implied consensus projections for a single event.

        One row per (market, player): the statistical value the betting
        market collectively implies — the line where the no-vig P(over)
        crosses 50%, taken as the median across contributing sportsbooks.
        Built for validating your own statistical/fantasy projections
        against the live market.

        These are MARKET-IMPLIED values computed purely from sportsbook
        prices — never a PropLine forecast, and no accuracy claim is made.
        DFS pick'em pricing is excluded; only genuine two-way Over/Under
        pairs contribute. ``player_id`` on each row is the same stable
        cross-book id served on /odds prop outcomes (None until the player
        has graded at least once).

        Paid tier required (Hobby and above); free tier receives the
        structure with ``projected_value`` / ``consensus_over_prob`` nulled
        and ``redacted: true``.

        Args:
            sport: Sport key (e.g. "football_nfl").
            event_id: Event ID (int or string).
            markets: Optional comma-separated string or list of market keys
                (e.g. ["player_pass_yds", "player_receptions"]).

        Returns:
            Dict with keys: id, sport_key, home_team, away_team,
            commence_time, method, projections, redacted, upgrade_url.
            Each projection: market_key, player, player_id,
            projected_value, consensus_over_prob, books_contributing,
            last_update.

        Example:
            >>> proj = client.get_event_projections("football_nfl", 25070)
            >>> for row in proj["projections"]:
            ...     print(row["player"], row["market_key"],
            ...           row["projected_value"])
        """
        params: dict[str, Any] = {}
        if markets:
            params["markets"] = (
                ",".join(markets) if isinstance(markets, list) else markets
            )
        return self._request(
            "GET",
            f"/sports/{sport}/events/{event_id}/projections",
            params=params,
        )

    def get_win_probability(self, sport: str, event_id: int | str | None = None) -> dict:
        """
        Each team's chance to win, before and during the game.

        The betting market's number: every sportsbook's moneyline with its
        margin removed, then the median across at least three books. Not a
        model of ours. ``None`` values mean fewer than three books have a
        fresh price. ``draw_prob`` is filled for soccer.

        Args:
            sport: Sport key (e.g. "basketball_nba").
            event_id: One game. Omit for every listed game (``events``).

        Paid tier required (Hobby and above); the free tier sees the games
        and the books with the numbers blank.

        Example:
            >>> for g in client.get_win_probability("basketball_nba")["events"]:
            ...     print(g["home_team"], g["home_win_prob"])
        """
        path = f"/sports/{sport}/win-probability" if event_id is None else (
            f"/sports/{sport}/events/{event_id}/win-probability")
        return self._request("GET", path)

    def get_win_probability_history(
        self,
        sport: str,
        event_id: int | str,
        pregame_hours: int | None = None,
        interval: str | None = None,
    ) -> dict:
        """
        Win probability over time for one game, for a chart (Hobby+).

        Args:
            pregame_hours: Hours before the start to include (0-168, default 24).
            interval: Time between in-play points: "30s", "1m" (default),
                "5m", "15m", "30m" or "1h".

        Returns:
            Dict with ``points`` (at, in_play, home_win_prob, away_win_prob,
            draw_prob, books) and ``winner`` once the game is final. A gap
            means too few books were pricing the game.
        """
        params: dict[str, Any] = {}
        if pregame_hours is not None:
            params["pregame_hours"] = pregame_hours
        if interval:
            params["interval"] = interval
        return self._request(
            "GET",
            f"/sports/{sport}/events/{event_id}/win-probability/history",
            params=params,
        )

    def get_event_facts(
        self,
        sport: str,
        event_id: int | str,
        markets: str | list[str] | None = None,
        player: str | None = None,
        limit: int | None = None,
        per_player: int | None = None,
    ) -> dict:
        """
        Printable facts about a game's player props.

        Today's main line against the player's own box scores: recent games,
        home or away, against this opponent, and streaks. Facts describe the
        past; the price already reflects them. Hobby+ (free gets the first 3).

        Example:
            >>> for f in client.get_event_facts("basketball_nba", 1035201)["facts"]:
            ...     print(f["text"])
        """
        params: dict[str, Any] = {}
        if markets:
            params["markets"] = (
                ",".join(markets) if isinstance(markets, list) else markets
            )
        if player:
            params["player"] = player
        if limit is not None:
            params["limit"] = limit
        if per_player is not None:
            params["per_player"] = per_player
        return self._request(
            "GET", f"/sports/{sport}/events/{event_id}/facts", params=params,
        )

    def get_event_best_line(
        self,
        sport: str,
        event_id: int | str,
        markets: str | list[str] | None = None,
        bookmakers: str | list[str] | None = None,
        include_links: bool = False,
    ) -> dict:
        """
        Cross-book best-line lookup for a single event.

        For each (market, player, line) tuple, returns the single best
        American price across every comparable book we carry, with the
        book name attached. Companion to get_event_ev: best-line tells
        you which book has the highest payout right now; +EV tells you
        whether that price beats a sharp no-vig fair line. Most line
        shoppers want both.

        DFS pick'em books (PrizePicks, Sleeper, Dabble, ParlayPlay,
        DraftKings Pick6) are excluded —
        their quotes aren't independently bettable payouts; Underdog is
        included only at its clean two-way lines
        (payout_multiplier == 1.0).

        Hobby tier or higher sees prices. Free tier gets a redacted
        teaser: the full structure — every line, side, book identity,
        and the best-first ranking — with every price set to None, plus
        ``redacted: True`` and an ``upgrade_url``.

        Args:
            sport: Sport key (e.g. "baseball_mlb").
            event_id: Event ID (int or string).
            markets: Optional comma-separated string or list of market
                keys to evaluate (e.g. ["pitcher_strikeouts", "h2h"]).
                Omit to include every market on the event.
            bookmakers: Optional comma-separated string or list of book
                keys (e.g. ["draftkings", "fanduel"]) — shop only the
                books you hold accounts at. Omit for all comparable
                books.
            include_links: When True, every price row carries a ``link``
                — that book's public event-page URL, the click-out for
                "go bet this". Books without a verified URL template
                return ``None``. Links appear on free-tier redacted
                responses too (navigation isn't the paid data). Also adds
                ``app_link`` — a mobile app-open deep link (ProphetX only
                today, ``None`` elsewhere).

        Returns:
            Dict with keys: id, sport_key, home_team, away_team,
            commence_time, books_considered, lines. Each line:
            market_key, description (player name or ""), point,
            sides. `sides` is a dict mapping side name (e.g. "Over",
            "Under", or a team name) to a dict with `best` (single
            BestPrice) and `all_prices` (list of BestPrice sorted
            best-first, one row per book). Each BestPrice has `book`,
            `book_title`, `price`, `last_update` (when that book last
            refreshed the market — discount stale quotes).

        Example:
            >>> bl = client.get_event_best_line("baseball_mlb", 12345)
            >>> for line in bl["lines"]:
            ...     for side, info in line["sides"].items():
            ...         print(f"{line['description']} {side} {line['point']}: "
            ...               f"{info['best']['price']} @ {info['best']['book_title']}")
        """
        params: dict[str, Any] = {}
        if markets:
            params["markets"] = (
                ",".join(markets) if isinstance(markets, list) else markets
            )
        if bookmakers:
            params["bookmakers"] = (
                ",".join(bookmakers) if isinstance(bookmakers, list) else bookmakers
            )
        if include_links:
            params["includeLinks"] = "true"
        return self._request(
            "GET",
            f"/sports/{sport}/events/{event_id}/best-line",
            params=params,
        )

    def get_parlay_link(self, outcome_ids: list[int | str] | str) -> dict:
        """
        One bet-slip link that puts several legs on a book's slip.

        Pass PropLine outcome ids (``outcome_id`` on
        ``get_event_best_line(..., include_links=True)`` price rows), 1-12,
        all at one book: DraftKings, FanDuel or Fanatics. The link LOADS the
        legs; the book may still refuse to combine them, so check the slip.
        No prices; every tier.

        Returns:
            Dict with ``book``, ``book_title``, ``bet_link``, ``legs`` (each
            with outcome_id, event_id, market_key, period, name,
            description, point, book_event_id, book_market_id,
            book_outcome_id) and ``note``.

        Example:
            >>> client.get_parlay_link([16263784960, 16263949931])["bet_link"]
        """
        ids = (
            outcome_ids if isinstance(outcome_ids, str)
            else ",".join(str(i) for i in outcome_ids)
        )
        return self._request(
            "GET", "/bet-links/parlay", params={"outcome_ids": ids}
        )

    def calc_event_ev(
        self,
        sport: str,
        event_id: int | str,
        market: str,
        name: str,
        price: int,
        point: float | None = None,
        description: str = "",
    ) -> dict:
        """
        Calculate EV% for a user-supplied price against the event's
        no-vig fair anchor. Useful for books PropLine doesn't carry —
        Caesars, BetMGM, Fanatics, BetUS, Hard Rock — where you have
        a price in hand and want to know if it's +EV against the
        sharp consensus we DO carry.

        Same fair-line math as `get_event_ev` (Pinnacle-preferred
        anchor, no-vig devigging) but takes one user price as input
        instead of returning every covered book's price as output.

        Hobby+ required (403 on free).

        Args:
            sport: Sport key (e.g. "baseball_mlb").
            event_id: Event ID (int or string).
            market: Market key — h2h / spreads / totals / pitcher_strikeouts / etc.
            name: Outcome name. Team name for h2h/spreads; "Over" or
                "Under" for totals and player props.
            price: American odds at your book, e.g. -118 or 145.
            point: Line/point for spreads, totals, and player props.
                Spread sign matters: -1.5 for the favorite. Omit for h2h.
            description: Player name for player-prop markets. Omit for
                game-line markets.

        Returns:
            Dict with: market, name, point, description, price,
            fair_source, fair_prob, implied_prob, ev_pct, is_plus_ev.

        Raises:
            On 404 (no fair-anchored line for the requested tuple) the
            response detail carries an `available_lines_for_market`
            list so you can correct the inputs.

        Example:
            >>> result = client.calc_event_ev(
            ...     "baseball_mlb", event_id=12614,
            ...     market="h2h", name="Pittsburgh Pirates", price=-118,
            ... )
            >>> print(f"EV {result['ev_pct']:+.2f}%  fair={result['fair_prob']}")
            EV +2.04%  fair=0.5523
        """
        params: dict[str, Any] = {
            "market": market,
            "name": name,
            "price": price,
        }
        if point is not None:
            params["point"] = point
        if description:
            params["description"] = description
        return self._request(
            "GET",
            f"/sports/{sport}/events/{event_id}/ev/calc",
            params=params,
        )

    def export_resolved_props(
        self,
        sport: str,
        market: str | None = None,
        bookmaker: str | None = None,
        since: str | None = None,
        until: str | None = None,
        out_path: str | None = None,
    ) -> str | bytes:
        """
        Download a bulk CSV export of resolved prop outcomes. Pro+ tier.

        Each row is one resolved outcome with event context, line, price,
        resolution (won/lost/push/void), and actual stat value. Use this
        for backtesting, model training, or statistical research —
        capabilities the-odds-api can't match since they don't resolve
        props.

        Args:
            sport: Sport key (e.g. "baseball_mlb"). Required.
            market: Optional market filter (e.g. "pitcher_strikeouts").
            bookmaker: Optional book filter (e.g. "draftkings").
            since: Optional ISO datetime lower bound on ``resolved_at``
                (e.g. "2026-04-01T00:00:00Z").
            until: Optional ISO datetime upper bound.
            out_path: If provided, stream the CSV to this file path and
                return the path. Otherwise return the full CSV as bytes.

        Returns:
            Path string if ``out_path`` was supplied, else the CSV content
            as bytes.

        Example (save to disk):
            >>> client.export_resolved_props(
            ...     sport="baseball_mlb",
            ...     market="pitcher_strikeouts",
            ...     since="2026-04-01T00:00:00Z",
            ...     out_path="./mlb-strikeouts.csv",
            ... )

        Example (parse in memory with pandas):
            >>> import io, pandas as pd
            >>> data = client.export_resolved_props("baseball_mlb")
            >>> df = pd.read_csv(io.BytesIO(data))
            >>> df.query("resolution == 'won'")["actual_value"].mean()
        """
        params: dict[str, Any] = {"sport": sport}
        if market:
            params["market"] = market
        if bookmaker:
            params["bookmaker"] = bookmaker
        if since:
            params["since"] = since
        if until:
            params["until"] = until

        url = f"{self.base_url}/exports/resolved-props"
        with self._client.stream("GET", url, params=params) as resp:
            self._capture_quota(resp)
            if resp.status_code == 401:
                raise AuthError(401, "Invalid API key")
            if resp.status_code == 403:
                resp.read()
                detail = resp.json().get("detail", "Pro tier required")
                raise PropLineError(403, detail)
            if resp.status_code >= 400:
                resp.read()
                raise PropLineError(resp.status_code, resp.text)

            if out_path:
                with open(out_path, "wb") as f:
                    for chunk in resp.iter_bytes():
                        f.write(chunk)
                return out_path
            return b"".join(resp.iter_bytes())

    def export_odds_history(
        self,
        sport: str,
        market: str | None = None,
        bookmaker: str | None = None,
        since: str | None = None,
        until: str | None = None,
        out_path: str | None = None,
    ) -> str | bytes:
        """
        Download the full line-movement time-series as CSV.

        One row per (outcome, snapshot): every recorded odds snapshot
        (price + line, per book, including period markets), not just the
        closing line. This is the raw tick history that no subscription
        tier can pull in bulk — Pro/Streaming get per-event
        ``get_odds_history`` only; this bulk firehose is exclusive to the
        one-time Historical Backfill pass and Enterprise.

        A full archive runs to gigabytes per sport — page month by month
        with ``since``/``until`` so each download stays manageable.

        Args:
            sport: Sport key (e.g. "baseball_mlb"). Required.
            market: Optional market filter (e.g. "pitcher_strikeouts").
            bookmaker: Optional book filter (e.g. "draftkings").
            since: Optional ISO datetime lower bound on ``recorded_at``
                (e.g. "2026-04-01T00:00:00Z").
            until: Optional ISO datetime upper bound on ``recorded_at``.
            out_path: If provided, stream the CSV to this file path and
                return the path. Otherwise return the full CSV as bytes.

        Returns:
            Path string if ``out_path`` was supplied, else the CSV content
            as bytes.

        Example (one month to disk):
            >>> client.export_odds_history(
            ...     sport="baseball_mlb",
            ...     since="2026-04-01T00:00:00Z",
            ...     until="2026-05-01T00:00:00Z",
            ...     out_path="./mlb-line-history-apr.csv",
            ... )
        """
        params: dict[str, Any] = {"sport": sport}
        if market:
            params["market"] = market
        if bookmaker:
            params["bookmaker"] = bookmaker
        if since:
            params["since"] = since
        if until:
            params["until"] = until

        url = f"{self.base_url}/exports/odds-history"
        with self._client.stream("GET", url, params=params) as resp:
            self._capture_quota(resp)
            if resp.status_code == 401:
                raise AuthError(401, "Invalid API key")
            if resp.status_code == 403:
                resp.read()
                detail = resp.json().get(
                    "detail", "Historical Backfill pass or Enterprise required"
                )
                raise PropLineError(403, detail)
            if resp.status_code >= 400:
                resp.read()
                raise PropLineError(resp.status_code, resp.text)

            if out_path:
                with open(out_path, "wb") as f:
                    for chunk in resp.iter_bytes():
                        f.write(chunk)
                return out_path
            return b"".join(resp.iter_bytes())

    def get_resolution_summary(self, days: int = 30) -> dict:
        """
        Factual volume of graded player props over the last N days.

        Aggregated counts only — a coverage proof (every outcome counted
        was graded against the real box score), never a profitability
        claim. Free tier.

        Args:
            days: Look-back window, 1-90 (default: 30)

        Returns:
            Dict with: days, total_graded (incl. void), total_settled
            (won/lost/push), events_graded, sports_covered, by_sport
            (list of {sport_key, title, graded, events}), and top_markets
            (top 12 {market_key, graded}).

        Example:
            >>> s = client.get_resolution_summary(days=30)
            >>> print(f"{s['total_graded']:,} props graded across "
            ...       f"{s['sports_covered']} sports")
        """
        return self._request(
            "GET", "/markets/resolution-summary", params={"days": days}
        )

    def get_event_ids(
        self,
        sport: str,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> list[dict]:
        """
        Event id crosswalk for one sport (free tier).

        One object per event from 3 days ago to 30 days ahead, carrying the
        ids needed to join PropLine events onto other feeds: ESPN
        (``espn_event_id``), the MLB Stats API (``mlb_game_pk``), team keys
        and ids, ids merged into this event (``merged_from_event_ids``), and
        each sportsbook's own event id + link under ``books``.

        Args:
            sport: Sport key (e.g. "baseball_mlb").
            from_date: Optional start date, YYYY-MM-DD (UTC), sent as
                ``from``. With ``to_date``, lists past events; the span
                may be up to 400 days.
            to_date: Optional end date, YYYY-MM-DD (UTC), sent as ``to``.

        Returns:
            List of dicts with: id, commence_time, home_team, away_team,
            home_team_key, away_team_key, home_team_id, away_team_id,
            espn_event_id, mlb_game_pk, merged_from_event_ids, and books
            ({bookmaker_key: {event_id, link}}).

        Example:
            >>> for e in client.get_event_ids("baseball_mlb"):
            ...     print(e["id"], e["mlb_game_pk"], list(e["books"]))
        """
        params = {"from": from_date, "to": to_date}
        return self._request(
            "GET",
            f"/sports/{sport}/ids",
            params={k: v for k, v in params.items() if v is not None} or None,
        )

    def lookup_event_ids(
        self,
        book: str | None = None,
        book_event_id: str | list[str] | None = None,
        espn_event_id: str | list[str] | None = None,
        mlb_game_pk: int | str | list | None = None,
        sport: str | None = None,
        home: str | None = None,
        away: str | None = None,
        kickoff: str | None = None,
        window_hours: float | None = None,
    ) -> dict:
        """
        Find PropLine events from someone else's id (free tier).

        Pass exactly one of ``book`` + ``book_event_id`` (a sportsbook's own
        event id), ``espn_event_id`` or ``mlb_game_pk``; a list sends up to 50.

        Or by names: ``sport`` + ``home`` + ``away`` + ``kickoff`` (ISO 8601)
        returns every event with those two teams (either order) within
        ``window_hours`` (default 6), closest first; ``ambiguous`` is true
        when more than one matches.

        Returns:
            Dict with ``events`` (the get_event_ids row plus query,
            sport_key, status, completed, home_score, away_score) and
            ``not_found``.

        Example:
            >>> client.lookup_event_ids(book="pinnacle", book_event_id="1612345678")
            >>> client.lookup_event_ids(sport="soccer_epl", home="Chelsea",
            ...     away="Man Utd", kickoff="2026-10-31T12:30:00Z")
        """
        def _join(v):
            return ",".join(str(x) for x in v) if isinstance(v, (list, tuple)) else str(v)
        params = {"book": book, "sport": sport, "home": home, "away": away,
                  "kickoff": kickoff, "window_hours": window_hours}
        if book_event_id is not None:
            params["book_event_id"] = _join(book_event_id)
        if espn_event_id is not None:
            params["espn_event_id"] = _join(espn_event_id)
        if mlb_game_pk is not None:
            params["mlb_game_pk"] = _join(mlb_game_pk)
        return self._request("GET", "/ids/lookup", params={k: v for k, v in params.items() if v is not None})

    def get_book_accuracy(
        self, days: int = 30, sport: str | None = None,
        type: str | None = None,
    ) -> dict:
        """
        Sportsbook accuracy report: how well each book prices player props.

        Each book's closing player-prop prices are de-vigged and scored
        (Brier) against the real result and against the other books on the
        same line. ``skill_bp`` > 0 means the book was closer to the result
        than the market average; ``margin_pct`` is the book's average
        overround. A pricing report, never a profit claim. Free tier.

        Args:
            days: Look-back window, 7-120 (default: 30)
            sport: Optional sport key (e.g. "baseball_mlb") to narrow it.
            type: "props" (default) or "game_lines": full-game moneylines,
                spreads and totals in the US leagues. Those rows carry
                ``lines`` instead of ``props`` and the total is
                ``total_lines``.

        Returns:
            Dict with: days, sport, method, total_props, books (list of
            {key, title, props, brier, consensus_brier, skill_bp,
            skill_ci95_bp, verdict, margin_pct}), by_sport and by_market
            (dicts of the same row shape). ``verdict`` is one of
            beats_market / trails_market / in_line.

        Example:
            >>> r = client.get_book_accuracy(days=30, sport="baseball_mlb")
            >>> for b in r["books"]:
            ...     print(b["title"], b["skill_bp"], b["verdict"])
        """
        params: dict = {"days": days}
        if sport:
            params["sport"] = sport
        if type:
            params["type"] = type
        return self._request("GET", "/books/accuracy", params=params)

    def get_golf_leaderboard(self, tour: str = "pga", event_id: str | int | None = None) -> dict:
        """
        This week's golf tournament, live: positions, totals, tee times,
        groups, and every player's score, par and yardage on each hole.
        Free tier.

        Hole scores cover the PGA, Korn Ferry and Champions tours; where
        there are none ``holes_available`` is False. ``seen_at`` on a hole is
        when PropLine first read the score, not when it was posted.

        Args:
            tour: One of pga, dp_world, liv, lpga, korn_ferry, champions.
            event_id: ``espn_event_id`` of another or a past tournament
                (see get_golf_tournaments).

        Example:
            >>> b = client.get_golf_leaderboard()
            >>> p = b["players"][0]
            >>> p["player_name"], p["total_to_par"], p["rounds"][-1]["holes"][-1:]
        """
        params: dict = {"tour": tour}
        if event_id is not None:
            params["event_id"] = str(event_id)
        return self._request("GET", "/golf/leaderboard", params=params)

    def get_golf_rounds(
        self,
        player: str,
        tour: str | None = None,
        limit: int = 20,
        since: str | None = None,
    ) -> dict:
        """
        A golfer's completed rounds, newest first, plus L5/L10/L20 averages.

        Every completed round for every player in the field, back to 2024.
        A round in progress is never included. Free tier.

        Args:
            player: Player name (case and accents ignored) or ESPN athlete id.
            tour: Optional comma-separated tours: pga, dp_world, liv, lpga,
                korn_ferry, champions. Omit for all.
            limit: Rounds to return, 1-200 (default 20).
            since: Optional YYYY-MM-DD; only rounds on or after it.

        Returns:
            Dict with player_name, player_id, tours, rounds (list of {tour,
            espn_event_id, tournament, season, round, round_date, strokes,
            to_par, holes, eagles, birdies, pars, bogeys,
            double_bogeys_or_worse}) and summary ({last_5, last_10,
            last_20}: rounds, avg_strokes, avg_to_par, avg_birdies,
            avg_bogeys). Hole counts are None where the source publishes only
            the round score (DP World, LPGA, some LIV rounds).

        Example:
            >>> r = client.get_golf_rounds("Scottie Scheffler", tour="pga")
            >>> r["summary"]["last_5"]["avg_strokes"]
        """
        params: dict = {"limit": limit}
        if tour:
            params["tour"] = tour
        if since:
            params["since"] = since
        return self._request("GET", f"/golf/players/{player}/rounds", params=params)

    def get_golf_tournaments(
        self,
        tour: str | None = None,
        season: int | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """
        Golf tournaments we hold round data for, newest first, with player
        and round counts. Free tier.

        Args:
            tour: Optional comma-separated tours (see get_golf_rounds).
            season: Optional season year.
            limit: 1-500 (default 50).
        """
        params: dict = {"limit": limit}
        if tour:
            params["tour"] = tour
        if season:
            params["season"] = season
        return self._request("GET", "/golf/tournaments", params=params)

    def get_injuries(
        self,
        sport: str,
        team: str | None = None,
        status: str | None = None,
    ) -> dict:
        """
        Current injury report for a sport (free tier).

        NFL, NCAAF, NBA, WNBA, NHL and MLB, from ESPN, refreshed every 10
        minutes. Players ESPN lists as cleared are left out.

        Args:
            sport: football_nfl, football_ncaaf, basketball_nba,
                basketball_wnba, hockey_nhl or baseball_mlb.
            team: Optional team name or abbreviation (e.g. "KC").
            status: Optional comma-separated status codes: out, doubtful,
                questionable, probable, day_to_day, injured_list, suspended,
                other.

        Returns:
            Dict with sport, count and players (list of {player_name,
            player_id, espn_athlete_id, team, team_abbr, position, status,
            status_code, injury_type, body_part, detail, side,
            expected_return, status_since, source_updated_at, source,
            fantasy_status, status_source, official_status, official_reason,
            official_report_at, official_game_at}).
            ``status_since`` is when the current status began.
            ``fantasy_status`` is ESPN's OUT/GTD/OFS (or None).
            ``status_source`` is "espn" or "nba_official". NBA rows carry
            the NBA's own official injury report designation in
            ``official_status`` (Out, Doubtful, Questionable, Probable,
            Available; None elsewhere), with ``official_reason``,
            ``official_report_at`` (the report's own timestamp) and
            ``official_game_at`` (tip-off the designation is for).
            ``source`` is "nba_official" for a player only the NBA's
            report lists (``espn_athlete_id`` is None then).

        Example:
            >>> r = client.get_injuries("football_nfl", status="out,questionable")
            >>> for p in r["players"]:
            ...     print(p["player_name"], p["team_abbr"], p["status"])
        """
        params: dict = {}
        if team:
            params["team"] = team
        if status:
            params["status"] = status
        return self._request("GET", f"/sports/{sport}/injuries", params=params)

    def get_injury_history(
        self,
        sport: str,
        days: int = 7,
        player: str | None = None,
    ) -> dict:
        """
        Every injury status change in the last ``days`` days, newest first
        (free tier). History starts 2026-10-18.

        Args:
            sport: Same sports as get_injuries.
            days: 1-90 (default 7).
            player: Optional player name (case-insensitive substring).

        Returns:
            Dict with sport, days, count, truncated and changes (list of
            {player_name, player_id, espn_athlete_id, team, old_status,
            new_status, new_status_code, changed_at, source_updated_at,
            change_type, official_report_at}).
            ``new_status`` is None when the player came off the report.
            ``change_type`` is "espn" or "official" (an NBA official
            report change; ``official_report_at`` is that report's time).
            Capped at 2,000 rows (``truncated``).

        Example:
            >>> h = client.get_injury_history("basketball_nba", days=3)
            >>> for c in h["changes"]:
            ...     print(c["changed_at"], c["player_name"], c["old_status"], "->", c["new_status"])
        """
        params: dict = {"days": days}
        if player:
            params["player"] = player
        return self._request("GET", f"/sports/{sport}/injuries/history", params=params)

    def get_event_plays(self, event_id: int | str, sport: str = "basketball_nba") -> dict:
        """
        Play-by-play for one NBA, EuroLeague, EuroCup, NHL, MLB, NFL or
        college football game, or the timed events of a soccer match (free tier).

        Pass ``sport="football_nfl"`` or ``"football_ncaaf"`` for football:
        every ESPN play with ``participants`` (``espn:{athleteId}`` + role:
        passer, rusher, receiver, tackler, ...), down, distance, yard line,
        yards and score.

        Pass ``sport="baseball_mlb"`` for MLB: one play per plate appearance
        with batter and pitcher ids (``mlb:{id}``), ``bases``, ``runners`` and
        score, and ``events``: every pitch with its real start and end time
        (``wall_time`` / ``end_time``), type, speed and hit data.

        Pass ``sport="hockey_nhl"`` for the NHL: every event (goals, shots,
        blocks, faceoffs, hits, penalties) with ``nhl:{playerId}`` ids, rink
        ``x``/``y``, ``strength`` and ``on_ice`` players per team from the
        NHL's shift charts (``on_ice_matches_strength`` per play).

        Pass ``sport="basketball_euroleague"`` or ``"basketball_eurocup"``:
        every play with ``euroleague:{code}`` player ids, clock, score, shots
        with court ``x``/``y``, ``starters`` and ``on_court``.

        Pass a soccer league (``sport="soccer_epl"``): goals, shots with pitch
        position, fouls, corners, offsides, cards and substitutions, each with
        the match ``clock``, its UTC ``wall_time`` and ``participants``
        (``espn:{athleteId}`` + role).

        NBA (2019-20 season on):

        Every play from the NBA's own feed: stable ``id``, ``period``,
        ``clock``, ``elapsed_seconds``, ``type``, ``player_id``
        (``nba:{personId}``) and the score. Shots carry ``shot_result``,
        ``points``, ``shot_distance``, ``x``/``y``, ``assist_player_id`` and
        ``block_player_id``; fouls carry ``foul_drawn_player_id``; free throws
        carry ``free_throw_number`` / ``free_throws_awarded``. Also returns
        ``players``, ``starters`` and per play ``on_court`` (five ids per team
        after that play) with ``on_court_verified``.

        Example:
            >>> g = client.get_event_plays(852580)
            >>> shots = [p for p in g["plays"] if p["type"] in ("2pt", "3pt")]
        """
        return self._request("GET", f"/sports/{sport}/events/{event_id}/plays")

    def get_lineups(
        self,
        sport: str,
        team: str | None = None,
        event_id: int | None = None,
        date: str | None = None,
    ) -> dict:
        """
        Lineups for NBA, NFL, NHL and soccer (free tier).

        Pass ``date`` or ``event_id`` for a past game's final roster. NBA
        goes back to 2023-10-24; before 2026-11-22 ``since`` and
        ``updated_at`` are None, because we did not record when they changed.

        NBA: the NBA's own lineups file, every 60 seconds. Five expected
        starters per team, then the confirmed lineup with bench and inactive
        players. NFL: ESPN's game roster from six hours before kickoff
        (starters, bench, inactives); expected until 90 minutes before
        kickoff, then confirmed. NHL: scratches, the dressed roster and the
        starting goalie once the teams file them (no projections).

        Args:
            sport: basketball_nba, football_nfl or hockey_nhl.
            team: Optional team name or abbreviation (e.g. "BOS").
            event_id: Optional PropLine event id, past or current.
            date: Optional past game date, "YYYY-MM-DD" (US-Eastern).

        Returns:
            Dict with sport, count and games (list of {event_id, game_date,
            source_game_id, teams}). Each team has team_abbr, team, home,
            status ("expected" or "confirmed"), updated_at and players (list
            of {player_name, player_id, position, role, status, since}).
            ``role`` is starter, bench, active (NHL: dressed) or inactive;
            ``since`` is when we first saw that role.

        Example:
            >>> r = client.get_lineups("basketball_nba", team="BOS")
            >>> for g in r["games"]:
            ...     for t in g["teams"]:
            ...         starters = [p["player_name"] for p in t["players"] if p["role"] == "starter"]
            ...         print(t["team_abbr"], t["status"], starters)
        """
        params: dict = {}
        if team:
            params["team"] = team
        if event_id is not None:
            params["event_id"] = event_id
        if date:
            params["date"] = date
        return self._request("GET", f"/sports/{sport}/lineups", params=params)

    def get_player_ids(
        self,
        sport: str = "basketball_nba",
        team: str | None = None,
        search: str | None = None,
    ) -> dict:
        """
        Player id crosswalk (free tier, NBA + NFL): every active player with
        our ``player_id`` (same as on odds outcomes), ``nba_person_id`` (NBA),
        ``espn_athlete_id``, ``jersey`` and ``position``. Refreshed daily.

        Args:
            sport: basketball_nba or football_nfl.
            team: Optional team name or abbreviation (e.g. "BOS").
            search: Optional name substring.

        Returns:
            Dict with sport, count, espn_matched, updated_at and players
            (list of {player_id, name, team, team_abbr, jersey, position,
            nba_person_id, espn_athlete_id, updated_at}).

        Example:
            >>> ids = client.get_player_ids("basketball_nba")
            >>> espn = {p["player_id"]: p["espn_athlete_id"] for p in ids["players"]}
        """
        params: dict = {}
        if team:
            params["team"] = team
        if search:
            params["search"] = search
        return self._request("GET", f"/sports/{sport}/players/ids", params=params)

    def get_lineup_history(
        self,
        sport: str,
        days: int = 7,
        player: str | None = None,
        event_id: int | None = None,
    ) -> dict:
        """
        Every lineup change in the last ``days`` days, newest first (free
        tier). History starts 2026-11-22.

        Args:
            sport: basketball_nba, football_nfl or hockey_nhl.
            days: 1-90 (default 7).
            player: Optional player name (case-insensitive substring).
            event_id: Optional PropLine event id.

        Returns:
            Dict with sport, days, count, truncated and changes (list of
            {event_id, game_date, team_abbr, team, player_name, player_id,
            position, old_role, new_role, old_status, new_status, changed_at,
            source_updated_at}). ``old_role`` is None when a player is first
            listed; ``new_role`` is None when he is dropped from the lineup.
            Capped at 2,000 rows (``truncated``).

        Example:
            >>> h = client.get_lineup_history("basketball_nba", days=1)
            >>> for c in h["changes"]:
            ...     print(c["changed_at"], c["player_name"], c["old_role"], "->", c["new_role"])
        """
        params: dict = {"days": days}
        if player:
            params["player"] = player
        if event_id is not None:
            params["event_id"] = event_id
        return self._request("GET", f"/sports/{sport}/lineups/history", params=params)

    def get_splits(
        self,
        sport: str,
        event_id: int | None = None,
        market: str | None = None,
    ) -> dict:
        """
        DraftKings betting splits (free tier): the share of DraftKings
        Sportsbook's own customers' money (``handle_pct``) and bet count
        (``bets_pct``) on each side of the main game lines. This is
        DraftKings' customers only, not the whole market.

        Args:
            sport: football_nfl, basketball_nba, hockey_nhl, baseball_mlb,
                basketball_wnba, mma_ufc, football_ncaaf, basketball_ncaab,
                basketball_ncaaw, soccer_epl, soccer_uefa_champions_league,
                soccer_uefa_europa_league or soccer_mls.
            event_id: Optional PropLine event id.
            market: Optional "moneyline", "spread" or "total".

        Returns:
            Dict with sport, source ("draftkings"), note, source_updated_at,
            fetched_at, count and games (list of {event_id, dk_event_id,
            home_team, away_team, commence_time, markets}). ``event_id`` is
            the PropLine id (None if unmatched). ``markets`` maps moneyline /
            spread / total to lists of {selection, side, point, price,
            handle_pct, bets_pct, last_change_at}; ``side`` is home, away,
            draw, over, under or None; ``price`` is American odds.

        Example:
            >>> r = client.get_splits("football_nfl", market="spread")
            >>> for g in r["games"]:
            ...     for s in g["markets"].get("spread", []):
            ...         print(g["away_team"], "@", g["home_team"], s["selection"],
            ...               s["handle_pct"], s["bets_pct"])
        """
        params: dict = {}
        if event_id is not None:
            params["event_id"] = event_id
        if market:
            params["market"] = market
        return self._request("GET", f"/sports/{sport}/splits", params=params)

    def get_split_history(
        self,
        sport: str,
        event_id: int | None = None,
        dk_event_id: str | int | None = None,
    ) -> dict:
        """
        Every recorded change in DraftKings' customers' handle % and bets %
        for one game, oldest first (free tier). Pass ``event_id`` or
        ``dk_event_id`` (one is required).

        Returns:
            Dict with sport, source, note, count, truncated and changes
            (list of {event_id, dk_event_id, market, selection, side, point,
            price, handle_pct, bets_pct, changed_at, source_updated_at}).

        Example:
            >>> h = client.get_split_history("football_nfl", event_id=12345)
            >>> for c in h["changes"]:
            ...     print(c["changed_at"], c["market"], c["selection"], c["handle_pct"], c["bets_pct"])
        """
        if event_id is None and dk_event_id is None:
            raise ValueError("get_split_history needs event_id or dk_event_id")
        params: dict = {}
        if event_id is not None:
            params["event_id"] = event_id
        if dk_event_id is not None:
            params["dk_event_id"] = dk_event_id
        return self._request("GET", f"/sports/{sport}/splits/history", params=params)

    def get_referees(
        self,
        sport: str,
        search: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> dict:
        """
        Referee card stats for a sport (free tier). 32 soccer leagues: the
        Premier League plus La Liga, Serie A, Bundesliga, Ligue 1, MLS,
        Championship, Eredivisie, Liga MX, Brasileirao, the UEFA cups,
        Libertadores, Sudamericana and others. Other sports return 404
        ``referees_not_available`` with ``available_sports``.

        Args:
            sport: Sport key (``soccer_epl``).
            search: Optional referee name substring.
            since: Optional start date, YYYY-MM-DD.
            until: Optional end date, YYYY-MM-DD.

        Returns:
            Dict with sport, count and referees (list of {referee, matches,
            yellow_cards, red_cards, yellow_cards_per_match,
            red_cards_per_match, cards_per_match, last_match, next_match}).

        Example:
            >>> r = client.get_referees("soccer_epl")
            >>> for ref in r["referees"]:
            ...     print(ref["referee"], ref["matches"], ref["cards_per_match"])
        """
        params: dict = {}
        if search:
            params["search"] = search
        if since:
            params["since"] = since
        if until:
            params["until"] = until
        return self._request("GET", f"/sports/{sport}/referees", params=params)

    def get_referee_matches(
        self,
        sport: str,
        name: str,
        since: str | None = None,
        until: str | None = None,
        limit: int | None = None,
    ) -> dict:
        """
        One referee's summary plus their matches with per-team cards
        (free tier). Same 32 soccer leagues as ``get_referees``; other sports
        return 404 ``referees_not_available``.

        Args:
            sport: Sport key (``soccer_epl``).
            name: Referee name (e.g. "Michael Oliver").
            since: Optional start date, YYYY-MM-DD.
            until: Optional end date, YYYY-MM-DD.
            limit: Optional max matches, 1-500 (default 100).

        Returns:
            Dict with the referee summary fields plus match_count and
            matches (list of {referee, event_id, commence_time, status,
            home_team, away_team, home_score, away_score, yellow_cards,
            red_cards, home_yellow_cards, home_red_cards,
            away_yellow_cards, away_red_cards}).

        Example:
            >>> m = client.get_referee_matches("soccer_epl", "Michael Oliver", limit=10)
            >>> for g in m["matches"]:
            ...     print(g["commence_time"][:10], g["home_team"], g["away_team"], g["yellow_cards"])
        """
        params: dict = {}
        if since:
            params["since"] = since
        if until:
            params["until"] = until
        if limit is not None:
            params["limit"] = limit
        return self._request(
            "GET",
            f"/sports/{sport}/referees/{quote(name, safe='')}/matches",
            params=params,
        )

    def get_market_coverage(
        self,
        sport: str,
        days: int | None = None,
        periods: bool | None = None,
    ) -> dict:
        """
        Every market each book is pricing on a sport's games in the next
        ``days`` days, and on how many of those games (free tier).

        Args:
            sport: Sport key (``football_nfl``).
            days: Games starting in the next N days, 1-7 (default 3).
            periods: Include quarter / half / inning markets (default False).

        Returns:
            Dict with sport_key, days, events (games in the window) and
            bookmakers (list of {key, title, events, prop_market_count,
            game_lines, props}). Each game_lines / props entry is
            {market, period, events, markets, last_update}.

        Example:
            >>> c = client.get_market_coverage("football_nfl", days=3)
            >>> for b in c["bookmakers"]:
            ...     print(b["key"], b["events"], "of", c["events"], b["prop_market_count"])
        """
        params: dict = {"sport": sport}
        if days is not None:
            params["days"] = days
        if periods is not None:
            params["periods"] = "true" if periods else "false"
        return self._request("GET", "/coverage/markets", params=params)

    def get_history_coverage(self, sport: str) -> dict:
        """
        When each book's odds history starts for a sport (free tier).

        Args:
            sport: Sport key (``baseball_mlb``).

        Returns:
            Dict with sport_key and bookmakers (list of {key, title,
            history_start, game_lines_start, props_start, latest_event,
            events, retired}).

        Example:
            >>> h = client.get_history_coverage("baseball_mlb")
            >>> for b in h["bookmakers"]:
            ...     print(b["key"], b["history_start"], b["props_start"])
        """
        return self._request("GET", "/coverage/history", params={"sport": sport})

    # ------------------------------------------------------------------
    # Webhooks (Streaming tier)
    # ------------------------------------------------------------------

    def create_webhook(
        self,
        url: str,
        events: list[str] | None = None,
        filter_sport_key: str | None = None,
        filter_event_id: int | None = None,
        filter_market_key: str | None = None,
        filter_player_name: str | None = None,
        filter_bookmaker_key: str | None = None,
        min_price_change_pct: float | None = None,
        min_steam_score: float | None = None,
        min_books_agreeing: int | None = None,
        min_ev_pct: float | None = None,
        max_ev_pct: float | None = None,
        ev_fair_source: str | None = None,
        batch_max: int | None = None,
        pregame_only: bool | None = None,
    ) -> dict:
        """
        Register a webhook subscription. Streaming tier only.

        The returned dict includes the full signing ``secret`` — this is the
        ONLY time the secret is returned. Subsequent calls return a masked
        value. Store it securely.

        Args:
            url: HTTPS URL that will receive POSTed events.
            events: Event types to subscribe to. Default: all.
                Valid values: "line_movement", "resolution", "steam",
                "market_suspended", "market_reopened", "ev", "line_added",
                "line_pulled", "availability", "stat_update", "play", "game_state",
                "injury", "lineup", "bet_settled", "bet_regraded".
                ``market_reopened`` fires when a market sent as
                ``market_suspended`` is back on the board, even at unchanged
                prices (``markets[]`` with ``suspended_at`` and current
                ``price``, ``reopened_at``).
                ``bet_settled`` / ``bet_regraded`` carry the result of a
                bet registered with :meth:`track_bets` (``bet_id``, ``ref``,
                ``result``, ``payout``, ``profit``, ``legs``; a regrade
                adds ``previous_result``). Only your own bets are sent.
                ``injury`` is one delivery per injury status change
                (``player_name``, ``player_id``, ``team``, ``old_status``,
                ``new_status`` (None when off the report),
                ``new_status_code``, ``injury_type``, ``expected_return``,
                ``changed_at``); reports are read every 10 minutes.
                ``play`` is live NBA play-by-play, one delivery per play
                (``action_number``, ``status`` new/edited/deleted,
                ``period``, ``clock``, ``team``, ``player``,
                ``other_players``, ``action_type``, ``shot_result``,
                ``points``, ``description``, ``home_score`` /
                ``away_score``); dedupe on (game_id, action_number, status).
                ``line_added`` / ``line_pulled`` are opt-in (never in the
                default): a book posted a new line on a game it already
                prices or a pulled line returned (``reason`` "new" /
                "returned", ``previous`` null), and we stopped serving a
                line the book pulled (sent once, ``current`` null). Same
                fields as line_movement. ``ev`` is the push version of
                ``get_event_ev``: one delivery per subscription per fresh
                pregame price whose EV% against the fair line falls in
                ``[min_ev_pct, max_ev_pct]``. Payload: sport_key, event,
                market_key, player_name, outcome_name, point,
                bookmaker_key, bookmaker_title, price, price_updated_at,
                fair_prob, fair_price, ev_pct, fair_source, fair_books,
                devig_method, timestamp. It is an analytical signal, not
                a claim of profit.
            filter_sport_key: Only deliver events for this sport
                (e.g. "baseball_mlb").
            filter_event_id: Only deliver events for this specific event.
            filter_market_key: Only deliver events for this market
                (e.g. "pitcher_strikeouts").
            filter_player_name: Case-insensitive substring match on the
                outcome's player_name.
            filter_bookmaker_key: Comma-separated book keys, the same
                vocabulary as the ``?bookmakers=`` query param (e.g.
                ``"draftkings,fanduel,pinnacle"``). Unset = all books;
                unknown keys match nothing. Applies to ``line_movement``,
                ``resolution`` and ``market_suspended``; ``steam`` is a
                cross-book consensus signal with no single book and is
                unaffected. A three-book filter on a sport-wide
                line_movement subscription typically cuts delivery volume
                ~85%.
            min_price_change_pct: Minimum % change in American odds to
                trigger a line_movement event. Point-only shifts always
                pass regardless. 0 = fire on any change.
            min_steam_score: Minimum 0-100 steam score to trigger a
                ``steam`` event (cross-book sharp-money move). Filters weak
                moves; null uses the detector's global floor.
            min_books_agreeing: ``market_suspended`` only — how many books
                must have pulled the same player/market on the same event
                before you are told. Unset/1 = every drop (right if you
                price off one book and need to know the instant its
                number vanishes); 3+ = corroborated late scratches only.
                Every payload carries ``books_agreeing`` regardless.
            pregame_only: True stops price events (``line_movement``,
                ``line_added``, ``line_pulled``, ``market_suspended``,
                ``market_reopened``, ``availability``) once the event has
                started. ``resolution`` still arrives.
            min_ev_pct: ``ev`` only — minimum EV% (0-100) to deliver.
                Unset uses 1.
            max_ev_pct: ``ev`` only — maximum EV% to deliver (drops
                implausibly large edges, usually stale prices). Unset = no
                cap; on ``update_webhook`` pass 0 to clear it.
            ev_fair_source: ``ev`` only — the fair-line anchor, same values
                as ``get_event_ev(fair_source=...)``: ``"consensus"`` or a
                comma list of anchor books (pinnacle, polymarket, kalshi,
                bovada, smarkets). Unset = the /ev default order; on
                ``update_webhook`` pass ``""`` to clear it. Invalid values
                are a 400.
            batch_max: Batched delivery opt-in (1-500). Up to N events
                arrive per POST as a signed envelope ``{"batch": true,
                "event_type": ..., "count": N, "events": [{"delivery_id":
                ..., "data": <per-event payload>}, ...]}`` with an
                ``X-PropLine-Batch`` header. Strongly recommended for
                high-volume subscriptions (sport-wide line_movement can
                exceed 1,000 events/min) — one POST per event caps your
                delivery rate at your endpoint's response time. ``0``
                reverts to per-event. JSON format only.

        Returns:
            Webhook dict with full ``secret`` field (only time it's revealed).

        Example:
            >>> wh = client.create_webhook(
            ...     "https://example.com/hooks/propline",
            ...     filter_sport_key="baseball_mlb",
            ...     min_price_change_pct=5.0,
            ... )
            >>> SECRET = wh["secret"]  # store this — it won't be shown again
        """
        body: dict[str, Any] = {"url": url}
        if events is not None:
            body["events"] = events
        if filter_sport_key is not None:
            body["filter_sport_key"] = filter_sport_key
        if filter_event_id is not None:
            body["filter_event_id"] = filter_event_id
        if filter_market_key is not None:
            body["filter_market_key"] = filter_market_key
        if filter_player_name is not None:
            body["filter_player_name"] = filter_player_name
        if filter_bookmaker_key is not None:
            body["filter_bookmaker_key"] = filter_bookmaker_key
        if min_price_change_pct is not None:
            body["min_price_change_pct"] = min_price_change_pct
        if min_steam_score is not None:
            body["min_steam_score"] = min_steam_score
        if min_books_agreeing is not None:
            body["min_books_agreeing"] = min_books_agreeing
        if min_ev_pct is not None:
            body["min_ev_pct"] = min_ev_pct
        if max_ev_pct is not None:
            body["max_ev_pct"] = max_ev_pct
        if ev_fair_source is not None:
            body["ev_fair_source"] = ev_fair_source
        if batch_max is not None:
            body["batch_max"] = batch_max
        if pregame_only is not None:
            body["pregame_only"] = pregame_only
        return self._request("POST", "/webhooks", json=body)

    def list_webhooks(self) -> list[dict]:
        """List your webhook subscriptions. Secret is masked."""
        return self._request("GET", "/webhooks")

    def get_webhook(self, webhook_id: int) -> dict:
        """Get a single webhook subscription. Secret is masked."""
        return self._request("GET", f"/webhooks/{webhook_id}")

    def update_webhook(
        self,
        webhook_id: int,
        url: str | None = None,
        events: list[str] | None = None,
        filter_sport_key: str | None = None,
        filter_event_id: int | None = None,
        filter_market_key: str | None = None,
        filter_player_name: str | None = None,
        filter_bookmaker_key: str | None = None,
        min_price_change_pct: float | None = None,
        min_steam_score: float | None = None,
        min_books_agreeing: int | None = None,
        min_ev_pct: float | None = None,
        max_ev_pct: float | None = None,
        ev_fair_source: str | None = None,
        batch_max: int | None = None,
        pregame_only: bool | None = None,
        active: bool | None = None,
    ) -> dict:
        """Update fields on a webhook. Only supplied fields are changed.

        ``min_ev_pct`` / ``max_ev_pct`` apply to ``ev`` events only;
        ``pregame_only=False`` turns in-play price events back on;
        ``max_ev_pct=0`` clears the cap; ``ev_fair_source=""`` clears the
        anchor override.
        """
        body: dict[str, Any] = {}
        if url is not None:
            body["url"] = url
        if events is not None:
            body["events"] = events
        if filter_sport_key is not None:
            body["filter_sport_key"] = filter_sport_key
        if filter_event_id is not None:
            body["filter_event_id"] = filter_event_id
        if filter_market_key is not None:
            body["filter_market_key"] = filter_market_key
        if filter_player_name is not None:
            body["filter_player_name"] = filter_player_name
        if filter_bookmaker_key is not None:
            body["filter_bookmaker_key"] = filter_bookmaker_key
        if min_price_change_pct is not None:
            body["min_price_change_pct"] = min_price_change_pct
        if min_steam_score is not None:
            body["min_steam_score"] = min_steam_score
        if min_books_agreeing is not None:
            body["min_books_agreeing"] = min_books_agreeing
        if min_ev_pct is not None:
            body["min_ev_pct"] = min_ev_pct
        if max_ev_pct is not None:
            body["max_ev_pct"] = max_ev_pct
        if ev_fair_source is not None:
            body["ev_fair_source"] = ev_fair_source
        if batch_max is not None:
            body["batch_max"] = batch_max
        if pregame_only is not None:
            body["pregame_only"] = pregame_only
        if active is not None:
            body["active"] = active
        return self._request("PATCH", f"/webhooks/{webhook_id}", json=body)

    def delete_webhook(self, webhook_id: int) -> dict:
        """Delete a webhook and cascade-remove its delivery history."""
        return self._request("DELETE", f"/webhooks/{webhook_id}")

    def test_webhook(self, webhook_id: int) -> dict:
        """Queue a sample ``test`` payload to the webhook's URL."""
        return self._request("POST", f"/webhooks/{webhook_id}/test")

    def list_webhook_deliveries(
        self,
        webhook_id: int,
        limit: int = 50,
        before_id: int | None = None,
    ) -> list[dict]:
        """
        Return recent delivery attempts for a webhook, newest first.

        Each delivery has ``status`` (pending/success/failed), ``response_code``,
        ``attempts``, ``delivered_at``, and the ``payload`` that was sent.

        ``before_id`` pages backwards: pass the smallest ``id`` from the
        previous page to get the next-older page. A page shorter than
        ``limit`` (max 200) is the last one.
        """
        params: dict = {"limit": limit}
        if before_id is not None:
            params["before_id"] = before_id
        return self._request(
            "GET",
            f"/webhooks/{webhook_id}/deliveries",
            params=params,
        )

    def replay_webhook_events(
        self,
        webhook_id: int,
        since_seq: int = 0,
        limit: int = 100,
    ) -> dict:
        """
        Re-read this subscription's events in order, from a cursor.

        Answers "my endpoint was down — what did I miss?". Every delivery
        carries an ``X-PropLine-Sequence`` header: a counter that is monotonic
        *within your subscription*. Store the highest one you have processed
        and pass it back here as ``since_seq``.

        Do NOT use ``X-PropLine-Delivery`` as the cursor. That id is global
        across every subscription, so the gaps you see in it are other
        customers' traffic and say nothing about your own stream.

        Events come back OLDEST FIRST (the opposite of
        :meth:`list_webhook_deliveries`, which is a newest-first debugging
        log), so you can replay them forward. Page by passing ``next_seq``
        back as ``since_seq`` while ``has_more`` is true; on an empty page
        ``next_seq`` equals the ``since_seq`` you sent, so the loop needs no
        special case.

        **Check ``truncated``.** True means events after your cursor have
        already aged out of retention (2 days, and at most 5,000 deliveries
        per subscription) and are gone — resync from the REST endpoints rather
        than assume you are current. Without that check a short list is
        indistinguishable from "nothing to catch up on".

        ``latest_seq`` is not subject to retention, so
        ``latest_seq - next_seq`` is an honest "how far behind am I" even when
        the rows themselves are gone. Sequence numbers always increase and
        never repeat, but are not guaranteed to be dense — treat a skipped
        number as normal and read ``truncated`` for actual loss.

        Does not count against your daily request quota.
        """
        return self._request(
            "GET",
            f"/webhooks/{webhook_id}/replay",
            params={"since_seq": since_seq, "limit": limit},
        )

    async def stream(
        self,
        webhook_id: int,
        since_seq: int = 0,
        *,
        reconnect: bool = True,
        ws_url: str | None = None,
        on_truncated=None,
        on_heartbeat=None,
    ):
        """
        Stream a websocket subscription as an async generator.

            async for ev in client.stream(12, since_seq=4180):
                print(ev["seq"], ev["event_type"], ev["data"])

        The subscription must have been created with ``transport="websocket"``.
        Same events, same filters, same ``seq`` as an HTTP webhook — one
        subscription, a different transport.

        **Reconnects and resumes from the last ``seq`` it saw**, which is the
        point of the sequence: a dropped connection is not a gap in your data.
        Pass ``reconnect=False`` for a single connection that ends on close.

        ``on_truncated(ready)`` fires when the server reports that events after
        your cursor aged out of retention. That is the one case streaming
        cannot make you whole — resync from the REST endpoints.

        ``on_heartbeat(frame)`` fires on connect and every 25s with the books
        we are still reading for this subscription's filters
        (``frame["books"]``: bookmaker_key, sport_key, pregame_read_at,
        read_age_seconds, reread_seconds, events). A quiet stream plus a
        fresh heartbeat means prices unchanged, not feed down.

        Requires the optional extra::

            pip install propline[stream]
        """
        try:
            import websockets
        except ImportError as exc:  # pragma: no cover - depends on install
            raise ImportError(
                "Websocket streaming needs the optional extra: "
                "pip install propline[stream]"
            ) from exc

        import asyncio
        import json as _json

        # ⚠️ Streaming has its OWN origin and does NOT derive from base_url.
        # Deriving it (the first cut did) sends the socket to
        # api.prop-line.com, which serves /v1/stream from the same app — so it
        # WORKS, and silently parks a persistent connection on the REST tier's
        # event loop, the exact thing the separate websocket tier prevents.
        # Pass ws_url only for self-hosted or local development.
        base = (ws_url or DEFAULT_WS_URL)
        base = base.replace("https://", "wss://").replace("http://", "ws://")
        base = base.rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        url = f"{base}/v1/stream"

        cursor = since_seq
        attempt = 0
        # Refusals that retrying cannot fix: a bad key, a tier without access,
        # a subscription that is not yours, a malformed auth. Only transport
        # failures and 4429 (at your connection limit) are worth retrying.
        terminal_codes = {4400, 4401, 4403, 4404}

        while True:
            try:
                async with websockets.connect(url) as ws:
                    await ws.send(_json.dumps({
                        "type": "auth",
                        "api_key": self.api_key,
                        "webhook_id": webhook_id,
                        "since_seq": cursor,
                    }))
                    async for raw in ws:
                        msg = _json.loads(raw)
                        kind = msg.get("type")
                        if kind == "ready":
                            attempt = 0      # a good handshake resets backoff
                            if msg.get("truncated") and on_truncated:
                                on_truncated(msg)
                        elif kind == "event":
                            # Advance BEFORE yielding so a consumer that breaks
                            # out still resumes from the right place.
                            cursor = msg["seq"]
                            yield msg
                        elif kind == "heartbeat" and on_heartbeat:
                            on_heartbeat(msg)
                        # "ping" needs no reply — it only keeps idle proxies
                        # from closing the connection.
            except Exception as exc:
                code = getattr(exc, "code", None)
                if code in terminal_codes:
                    raise
                if not reconnect:
                    raise
            else:
                if not reconnect:
                    return
            # Capped exponential backoff: uncapped, a long outage leaves
            # clients reconnecting hours apart; uncapped the other way, they
            # stampede.
            await asyncio.sleep(min(30.0, 0.5 * (2 ** attempt)))
            attempt += 1

    @staticmethod
    def verify_signature(secret: str, timestamp: str, body: bytes, signature: str) -> bool:
        """
        Verify that an inbound webhook delivery was signed by PropLine.

        Use this in your receiver to authenticate requests before trusting
        their payloads. Compares HMAC-SHA256(secret, f"{timestamp}." + body)
        against the provided signature in constant time.

        Args:
            secret: The webhook's signing secret (from ``create_webhook``).
            timestamp: Value of the ``X-PropLine-Timestamp`` header.
            body: Raw request body bytes.
            signature: Value of the ``X-PropLine-Signature`` header.

        Returns:
            True if the signature matches, False otherwise.

        Example (FastAPI receiver):
            >>> @app.post("/hooks/propline")
            ... async def receive(request: Request):
            ...     body = await request.body()
            ...     ok = PropLine.verify_signature(
            ...         SECRET,
            ...         request.headers["X-PropLine-Timestamp"],
            ...         body,
            ...         request.headers["X-PropLine-Signature"],
            ...     )
            ...     if not ok:
            ...         raise HTTPException(401, "bad signature")
        """
        message = f"{timestamp}.".encode() + body
        expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)

    # ------------------------------------------------------------------

    def grade_clv(self, bets: list[dict], devig: str | None = None) -> dict:
        """
        Grade placed bets against their closing lines (CLV).

        Closing line value is the only durable proxy for whether a
        bettor has edge: did the price you took beat the number the
        market settled on? Send the bets you actually placed and each
        comes back with its closing price, the de-vigged closing fair
        probability, CLV, and — once the game settles — the graded
        result and actual stat value.

        Stateless: nothing is stored server-side.

        Hobby+ required. Free tier receives the full structure and
        match verdicts with every number nulled.

        Args:
            bets: Up to 500 bet dicts. Required keys per bet:
                sport_key, event_id, market, bookmaker, selection,
                price. Optional: ref (echoed back so you can align
                rows without relying on order), side ("Over"/"Under";
                omit for YES-only props), point, period, stake
                (defaults to 1 unit for profit_units).

        Returns:
            Dict with `summary` and `bets`. Each graded bet carries
            closing_price, closing_point, closing_at, closing_is_stale,
            closing_is_final, fair_source, closing_fair_prob, clv_pct,
            ev_vs_close_pct, beat_close, resolution, actual_value.

        Note:
            TWO CLV numbers are returned deliberately. `clv_pct` is
            price-vs-price — familiar and quotable, but vig-blind, so
            it flatters a bet taken on the juicy side of a wide market.
            `ev_vs_close_pct` scores your price against the DE-VIGGED
            close and is the honest one. They can disagree by several
            points on the same bet.

            The de-vig uses the sharpest book quoting that line at
            close (reported as `fair_source`), not the book you bet
            at — de-vigging your own book always returns a negative
            number, because you paid its hold.

            Bets whose event has not started carry
            `closing_is_final: False`, are counted in
            `summary["pending"]`, and are excluded from the summary
            averages: before kickoff the "closing" price is just the
            latest price, so its CLV is ~0 by construction.

            Matching is fail-closed. A bet that cannot be pinned to
            exactly one stored outcome returns `matched: False` with an
            `unmatched_reason` rather than a confident wrong match.

        Example:
            >>> res = client.grade_clv([{
            ...     "ref": "b1",
            ...     "sport_key": "baseball_mlb",
            ...     "event_id": 150791,
            ...     "market": "batter_hits_runs_rbis",
            ...     "bookmaker": "lowvig",
            ...     "selection": "Drake Baldwin",
            ...     "side": "Under",
            ...     "point": 0.5,
            ...     "price": 145,
            ...     "stake": 1,
            ... }])
            >>> print(res["summary"]["avg_ev_vs_close_pct"])
            0.08

        ``devig`` picks how the closing anchor's vig is removed before
        ``closing_fair_prob`` / ``ev_vs_close_pct``: ``"multiplicative"``
        (default) or ``"shin"``. Same vocabulary as ``get_event_ev``;
        echoed as ``devig_method``.
        """
        params = {"devig": devig} if devig else None
        return self._request("POST", "/clv/grade", json=bets, params=params)

    def settle_bets(self, bets: list[dict]) -> dict:
        """
        Settle placed bets: won, lost, push, void, half_won or half_lost.

        Singles or parlays. The book and the line are free: a bet at a book
        PropLine does not carry, or at a line nobody posted, still settles
        from the same box score the grader used (``source: "computed"``).
        Asian quarter lines settle as two half-stakes. Stateless.

        Hobby+ required. Free tier sees the structure with results hidden.

        Args:
            bets: Up to 200 bet dicts. A single bet has sport_key,
                event_id, market, selection, and optionally side, point,
                period, team (for a team total), bookmaker, price, stake
                and ref. A parlay has ``legs`` (a list of those leg dicts,
                each with its own price) plus optional price and stake.

        Returns:
            Dict with ``summary`` and ``bets``. Each bet has ``result``,
            ``payout``, ``profit`` and ``legs``; each leg has ``result``,
            ``actual_value``, ``source`` and, when unmatched, ``reason``.

        Example:
            >>> res = client.settle_bets([{
            ...     "sport_key": "baseball_mlb", "event_id": 150791,
            ...     "market": "totals", "selection": "Over", "side": "Over",
            ...     "point": 7.75, "price": -105, "stake": 10,
            ... }])
            >>> res["bets"][0]["result"]
            'half_won'
        """
        return self._request("POST", "/bets/settle", json=bets)

    def track_bets(self, bets: list[dict]) -> dict:
        """
        Register bets once; PropLine settles them when their games grade.

        Same bet dicts as :meth:`settle_bets`, plus an optional ``ref``
        (sending the same ``ref`` again returns the bet already held, so a
        retry is safe). Each bet is settled when its games are graded and
        pushed to your webhooks as a ``bet_settled`` event; an official
        stat correction that changes a sent result pushes ``bet_regraded``.
        A bet that cannot be matched comes back ``status: "rejected"``
        with a ``reason`` and is not stored.

        Hobby+ required. Hobby and Pro hold 500 open bets and read results
        with :meth:`list_tracked_bets`; Streaming Lite (10,000) and
        Streaming (100,000) also get the webhook push.

        Args:
            bets: Up to 200 bet dicts (see :meth:`settle_bets`).

        Returns:
            Dict with ``bets`` (each with ``bet_id``, ``ref``, ``status``,
            ``result``, ``legs``), ``open_bets``, ``open_bet_limit`` and
            ``push``.

        Example:
            >>> res = client.track_bets([{
            ...     "ref": "slip-123", "stake": 10,
            ...     "sport_key": "basketball_nba", "event_id": 412345,
            ...     "market": "player_points", "selection": "Jayson Tatum",
            ...     "side": "Over", "point": 27.5, "price": -115,
            ... }])
            >>> res["bets"][0]["status"]
            'open'
        """
        return self._request("POST", "/bets", json=bets)

    def list_tracked_bets(
        self,
        status: str | None = None,
        since: str | None = None,
        before_id: int | None = None,
        limit: int = 100,
    ) -> dict:
        """
        List tracked bets, newest first.

        Args:
            status: "open", "settled" or "expired". Default: all.
            since: ISO timestamp; only bets settled or regraded at or after it.
            before_id: Page back from this ``bet_id`` (``next_before_id``
                from the previous page).
            limit: 1-500.

        Returns:
            Dict with ``bets``, ``open_bets``, ``open_bet_limit``, ``push``
            and ``next_before_id``.
        """
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        if since:
            params["since"] = since
        if before_id is not None:
            params["before_id"] = before_id
        return self._request("GET", "/bets", params=params)

    def get_tracked_bet(self, bet_id: int) -> dict:
        """One tracked bet: status, result, payout, profit and legs."""
        return self._request("GET", f"/bets/{bet_id}")

    def untrack_bet(self, bet_id: int) -> None:
        """Stop tracking a bet. No webhook is sent for it afterwards.

        A verified pick (see :meth:`add_verified_picks`) cannot be removed.
        """
        self._request("DELETE", f"/bets/{bet_id}")

    def create_record(
        self,
        handle: str | None = None,
        display_name: str | None = None,
        bio: str | None = None,
    ) -> dict:
        """
        Create your public verified record, or edit its name / bio.

        The record lives at ``https://prop-line.com/record/{handle}``.
        One per account. Hobby+ required.

        Args:
            handle: 3-30 characters (a-z, 0-9, ``_`` or ``-``). Required
                the first time; fixed once set.
            display_name: Shown on the page (up to 40 characters).
            bio: One line, up to 160 characters.

        Returns:
            Dict with ``handle``, ``display_name``, ``bio`` and ``url``.
        """
        body = {k: v for k, v in
                {"handle": handle, "display_name": display_name, "bio": bio}.items()
                if v is not None}
        return self._request("POST", "/record", json=body)

    def get_my_record(self) -> dict:
        """Your record profile (``handle``, ``display_name``, ``bio``, ``url``)."""
        return self._request("GET", "/record")

    def add_verified_picks(self, picks: list[dict]) -> dict:
        """
        Add picks to your public verified record.

        Same bet dicts as :meth:`track_bets`; every leg needs a ``price``.
        A pick is accepted only when its game has not started and its
        price is no better than the best price a sportsbook PropLine
        carries was showing for that exact selection and line. Stakes are
        units (max 5, default 1); full-game markets only; parlays up to 10
        legs, one leg per game. Picks cannot be edited or deleted. Up to 50
        a day.

        Returns:
            Same shape as :meth:`track_bets`. A refused pick has
            ``status: "rejected"`` and a ``reason`` such as
            ``event_started``, ``price_not_available`` or
            ``no_market_price``.

        Example:
            >>> client.create_record("sharp_guy", "Sharp Guy")
            >>> res = client.add_verified_picks([{
            ...     "ref": "nov22-1", "stake": 1,
            ...     "sport_key": "basketball_nba", "event_id": 412345,
            ...     "market": "player_points", "selection": "Jayson Tatum",
            ...     "side": "Over", "point": 27.5, "price": -115,
            ... }])
        """
        return self._request("POST", "/record/picks", json=picks)

    def get_record(
        self, handle: str, limit: int = 100, before_id: int | None = None
    ) -> dict:
        """
        A tipster's public verified record. No paid plan needed.

        Returns:
            Dict with ``handle``, ``display_name``, ``all_time`` and
            ``last_30_days`` (``picks``, ``won``, ``lost``,
            ``push_or_void``, ``win_pct``, ``units_staked``,
            ``units_profit``, ``roi_pct``), ``pending``,
            ``not_yet_started`` and ``picks`` (newest first; a pick is
            listed once its game has started). Page with ``before_id`` =
            ``next_before_id``.
        """
        params: dict[str, Any] = {"limit": limit}
        if before_id is not None:
            params["before_id"] = before_id
        return self._request("GET", f"/records/{handle}", params=params)

    def create_slip(
        self, bet_ids: list[int] | None = None, title: str | None = None
    ) -> dict:
        """
        Make a public share link for some of your tracked bets.

        ``bet_ids`` omitted = your open bets (newest 20). Returns
        ``slip_id``, ``url`` (prop-line.com/slip/{slip_id}), ``title`` and
        ``bet_ids``. Up to 20 bets per slip. Hobby+.
        """
        body: dict[str, Any] = {}
        if bet_ids is not None:
            body["bet_ids"] = bet_ids
        if title is not None:
            body["title"] = title
        return self._request("POST", "/slips", json=body)

    def list_slips(self) -> list[dict]:
        """Your shared slips, newest first."""
        return self._request("GET", "/slips")

    def delete_slip(self, slip_id: str) -> None:
        """Take a share link down. The bets themselves are untouched."""
        self._request("DELETE", f"/slips/{slip_id}")

    def get_slip(self, slip_id: str) -> dict:
        """
        A shared slip with live status. No paid plan needed.

        Returns ``title``, ``summary`` (``bets``, ``open``, ``won``,
        ``lost``, ``push_or_void``, ``staked``, ``to_win``, ``profit``)
        and ``bets``; each leg carries ``game`` (score, ``period``,
        ``clock``) and, while live, ``progress`` (``stat_label``,
        ``value``, ``line``). Cached 30 seconds.
        """
        return self._request("GET", f"/slips/{slip_id}")

    def price_parlay(
        self, legs: list[dict], price: int | None = None, devig: str | None = None
    ) -> dict:
        """
        Fair price of a parlay across games, and every book's price for it.

        Each leg (sport_key, event_id, market, selection, optional side,
        point, team, price) is matched to the no-vig fair line /ev uses.
        Returns fair_prob / fair_price for the parlay, best_legs_price,
        ``books`` (each book that prices every leg, with ev_pct) and
        offered_ev_pct when ``price`` is given. Legs on the same event are
        flagged ``same_game`` (the fair price assumes independent legs).
        2-15 legs. Hobby+.

        Example:
            >>> client.price_parlay([
            ...     {"sport_key": "basketball_nba", "event_id": 287401,
            ...      "market": "h2h", "selection": "Detroit Pistons"},
            ...     {"sport_key": "basketball_nba", "event_id": 287402,
            ...      "market": "h2h", "selection": "Atlanta Hawks"},
            ... ], price=180)
        """
        body = {"legs": legs}
        if price is not None:
            body["price"] = price
        if devig:
            body["devig"] = devig
        return self._request("POST", "/parlay/price", json=body)

    def quote_parlay(
        self,
        legs: list[dict],
        bookmaker: str = "fanduel",
        max_quote_age: float | None = None,
    ) -> dict:
        """
        A sportsbook's own price for one whole ticket (SGP+): same-game groups
        and picks from other games together, any sports. The book's answer
        for that exact ticket, never prices multiplied by PropLine
        (``price_parlay`` does that).

        Args:
            legs: 2-15 leg dicts from up to 10 events. Each has ``sport_key``,
                ``event_id`` and the fields ``price_sgp`` takes (market, name,
                description, point, period, team, or book_outcome_id). Legs
                that share an event are a same-game group.
            bookmaker: "fanduel", "novig", or "all" for both.
            max_quote_age: oldest stored quote you accept, 2-15 seconds. The
                same ticket is otherwise shared for 15 seconds.

        Returns:
            ``events``, ``same_game_groups``, ``quotes`` (one per book:
            ``quoted``, ``price``, ``price_decimal``, ``independent_price``,
            ``priced_at``, ``cached``, ``expires_at`` (Novig only), ``legs``),
            ``errors`` and ``best_bookmaker``. A leg that does not match
            exactly one selection raises a 422 ``leg_unmatched`` on a
            single-book call. Hobby+; free sees the legs with prices None.

        Example:
            >>> res = client.quote_parlay([
            ...     {"sport_key": "basketball_nba", "event_id": 1026628,
            ...      "market": "h2h", "name": "Charlotte Hornets"},
            ...     {"sport_key": "basketball_nba", "event_id": 1026628,
            ...      "market": "totals", "name": "Over", "point": 193.5},
            ...     {"sport_key": "basketball_nba", "event_id": 1026629,
            ...      "market": "h2h", "name": "Brooklyn Nets"},
            ... ], bookmaker="all")
            >>> print(res["best_bookmaker"], [q["price"] for q in res["quotes"]])
            novig [1787, 1883]
        """
        body: dict = {"bookmaker": bookmaker, "legs": legs}
        if max_quote_age is not None:
            body["max_quote_age"] = max_quote_age
        return self._request("POST", "/parlay/quote", json=body)

    def price_sgp(
        self,
        sport_key: str,
        event_id: int | str,
        legs: list[dict],
        bookmaker: str = "fanduel",
        include_estimates: bool = False,
    ) -> dict:
        """
        Price a same-game parlay at the book's own correlated odds.

        Send two to ten legs from ONE event and get back the book's own
        price for that exact slip — what a FanDuel customer would be
        offered for it at that moment, not a model of it — beside
        `independent_price` (the product of the live single-leg prices)
        and `correlation_factor` (their ratio: the correlation the book
        is charging, below 1, or paying, above 1, for).

        Book-native. `bookmaker` is "fanduel" (its own betslip pricer),
        "draftkings" (its SGP widget's pricer) or "betonlineag" / "lowvig"
        (the Sportcast engine both Chico brands embed, same builder
        price); an unsupported value raises a 422.
        Pass "all" to quote every supported book on the same legs in one
        call: the response is then ``{quotes: [<one single-book response
        per book that answered>], errors: [{bookmaker, status, error,
        detail}], best_bookmaker}`` — `best_bookmaker` is the quoted book
        paying the most, i.e. the one charging the smallest correlation
        reduction on these legs.

        Hobby+ required. Free tier receives the matched legs with every
        price nulled (`redacted: True`) and never triggers a book call.

        Args:
            sport_key: e.g. "baseball_mlb".
            event_id: PropLine event id.
            legs: 2-10 leg dicts named exactly as /odds names an outcome:
                market, name, description ("" for game lines), point
                (omit for h2h / YES-only props), period (omit for full
                game), and `team` for a TEAM total (the team as /odds
                serves it in the market's `team` field; omit for the game
                total — a totals leg with no team matches the game total
                only). Or `book_outcome_id` from includeBookIds=True,
                which overrides the other fields; on betonlineag / lowvig
                that is Sportcast's settlement id (e.g. MatchWinner_Home).
            bookmaker: "fanduel", "draftkings", "betonlineag", "lowvig" — or "all".
            include_estimates: with bookmaker="all", add `estimates`:
                PropLine's own ESTIMATE of the DraftKings parlay price (not
                a DraftKings price; DraftKings' own is off since
                2026-12-22 except the parlays it shows publicly). Pregame:
                NBA and NFL 2-3 legs, NHL 2 legs. `sgp_price` is None
                and `reason` says why when there is no estimate.

        Returns:
            Dict with `quoted`, `sgp_price` / `sgp_price_decimal`,
            `independent_price` / `independent_price_decimal`,
            `correlation_factor`, `priced_at`, and `legs` — each with
            `team` (the team a team total is scoped to, None for the game
            total), `price` (our stored price), `book_price` (the live single
            price the book quoted in the same call), `accepted` and the
            book's own `failure_code` when it refused the leg.

        Note:
            Matching is fail-closed. A leg that does not pin to exactly
            one stored outcome raises a 422 `leg_unmatched` naming the
            leg — an Over with no point on an event carrying two total
            lines is refused, not guessed. `quoted: False` means the
            book will not offer that combination as a same-game parlay.
            Quotes for an identical slip are shared for 15 seconds.

        Example:
            >>> res = client.price_sgp("baseball_mlb", 150791, [
            ...     {"market": "h2h", "name": "St. Louis Cardinals"},
            ...     {"market": "batter_1plus_hits", "name": "Freddie Freeman",
            ...      "description": "Freddie Freeman"},
            ... ])
            >>> print(res["sgp_price"], res["independent_price"], res["correlation_factor"])
            592 322 1.6387
        """
        body: dict = {"bookmaker": bookmaker, "legs": legs}
        if include_estimates:
            body["include_estimates"] = True
        return self._request(
            "POST",
            f"/sports/{sport_key}/events/{event_id}/sgp",
            json=body,
        )

    def get_quick_sgps(self, sport_key: str, event_id: int | str) -> dict:
        """
        DraftKings' own ready-made same-game parlays for a game, with its
        real prices. Pregame only. Hobby+ gets prices, free gets None.

        Returns:
            Dict with `count`, `priced_at`, `reason` (why there are none) and
            `parlays`, shortest price first: each has `legs` (named as /odds
            names them, plus DraftKings' own `label`; `market` is None for a
            leg we do not carry), `sgp_price`, `sgp_price_decimal`,
            `independent_price`, `independent_price_decimal` and
            `correlation_factor`.

        Example:
            >>> for p in client.get_quick_sgps("basketball_nba", 139523)["parlays"]:
            ...     print(p["sgp_price"], [leg["label"] for leg in p["legs"]])
        """
        return self._request("GET", f"/sports/{sport_key}/events/{event_id}/sgp/quick")

    # ------------------------------------------------------------------

    def close(self):
        """Close the HTTP client."""
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
