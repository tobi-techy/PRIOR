"""Live CoinGecko onchain token price. Not a historical candle.

Checked 3 Dec 2026 against
https://docs.coingecko.com/reference/onchain-simple-price

GET /onchain/simple/networks/{network}/token_price/{addresses}

Pro base https://pro-api.coingecko.com/api/v3, header x-cg-pro-api-key.
Demo base https://api.coingecko.com/api/v3, header x-cg-demo-api-key.
Network id `solana` is the GeckoTerminal id.

Callers stamp known_at when this function returns. This module does not
accept a timestamp and does not invent a price when the mint is missing.
"""

from __future__ import annotations

import json
from typing import Callable
from urllib import error, parse, request

from pydantic import BaseModel, ConfigDict

PRO_BASE = "https://pro-api.coingecko.com/api/v3"
DEMO_BASE = "https://api.coingecko.com/api/v3"
SOURCE = "coingecko_onchain"
NETWORK_IDS = {"solana": "solana", "ethereum": "eth", "eth": "eth"}


class PriceSourceError(Exception):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"coingecko onchain price failed: {status}")


class SpotPrice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    price_usd: float | None
    liquidity_usd: float | None
    dead: bool
    source: str


class HttpRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    headers: dict[str, str]


class HttpResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: int
    body: str


Transport = Callable[[HttpRequest], HttpResponse]


class MinuteCandle(BaseModel):
    """The one minute candle that contains an instant: its open time and its close.

    `endpoint` is the path that answered, so a stored measurement names the read behind it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    start: int
    close: float
    endpoint: str


class MinuteBar(BaseModel):
    """A minute bar with the open as well as the close: what a caller needs to price a late fill."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start: int
    open: float
    close: float


class CoinGeckoOnchainPrice:
    def __init__(self, api_key: str, *, tier: str = "pro", transport: Transport | None = None) -> None:
        key = api_key.strip()
        if not key:
            raise ValueError("api_key is required")
        if tier not in {"pro", "demo"}:
            raise ValueError("tier must be pro or demo")
        self._api_key = key
        self._tier = tier
        self._transport = transport or _urllib_transport

    def fetch_spot_price(self, *, chain: str, mint: str) -> SpotPrice:
        if not mint:
            raise ValueError("mint is required")
        network = NETWORK_IDS.get(chain, chain)
        url = token_price_url(_base(self._tier), network, mint)
        response = self._transport(HttpRequest(url=url, headers=_headers(self._tier, self._api_key)))
        if response.status != 200:
            raise PriceSourceError(response.status)
        return parse_token_price(response.body, mint)

    def fetch_candle(self, *, chain: str, mint: str, due_at, horizon: str) -> float | None:
        """Close of the hour candle that ended at or before due_at. None if the source has no such bar."""

        from datetime import datetime

        if not isinstance(due_at, datetime):
            return None
        network = NETWORK_IDS.get(chain, chain)
        before = int(due_at.timestamp())
        url = (
            f"{_base(self._tier)}/onchain/networks/{parse.quote(network, safe='')}"
            f"/tokens/{parse.quote(mint, safe='')}/ohlcv/hour"
            f"?aggregate=1&limit=6&currency=usd&before_timestamp={before}"
        )
        response = self._transport(HttpRequest(url=url, headers=_headers(self._tier, self._api_key)))
        if response.status != 200:
            return None
        return candle_close_before(response.body, before)

    def fetch_minute_candle(self, *, chain: str, mint: str, at: datetime) -> MinuteCandle | None:
        """The minute candle that contains `at`, with the close of the trades inside that minute.

        One request, no fallback to a neighbouring minute: a candle for another minute is a
        different reference price, and this module does not hand one out. `None` means the pool
        traded nothing in that minute; a refused read raises `PriceSourceError`.
        """

        if not mint:
            raise ValueError("mint is required")
        network = NETWORK_IDS.get(chain, chain)
        epoch = int(at.timestamp())
        endpoint = f"/onchain/networks/{network}/tokens/{mint}/ohlcv/minute"
        url = (
            f"{_base(self._tier)}{endpoint}"
            f"?aggregate=1&limit=2&currency=usd&before_timestamp={epoch}"
        )
        response = self._transport(HttpRequest(url=url, headers=_headers(self._tier, self._api_key)))
        if response.status != 200:
            raise PriceSourceError(response.status)
        candle = minute_candle_at(response.body, epoch)
        if candle is None:
            return None
        start, close = candle
        return MinuteCandle(start=start, close=close, endpoint=endpoint)

    def fetch_minute_bars(
        self,
        *,
        chain: str,
        mint: str,
        limit: int = 5,
        before: datetime | None = None,
    ) -> tuple[MinuteBar, ...]:
        """The newest minute bars for the token, oldest first.

        Measuring one fill reads one candle (`fetch_minute_candle`); this wider look is for callers
        placing a fill against a bar that has already closed and the bar after it. A refused read
        raises `PriceSourceError`; an answer with no usable bar is an empty tuple.
        """

        if not mint:
            raise ValueError("mint is required")
        network = NETWORK_IDS.get(chain, chain)
        query: dict[str, str | int] = {"aggregate": 1, "limit": max(1, limit), "currency": "usd"}
        if before is not None:
            query["before_timestamp"] = int(before.timestamp())
        url = (
            f"{_base(self._tier)}/onchain/networks/{parse.quote(network, safe='')}"
            f"/tokens/{parse.quote(mint, safe='')}/ohlcv/minute?{parse.urlencode(query)}"
        )
        response = self._transport(HttpRequest(url=url, headers=_headers(self._tier, self._api_key)))
        if response.status != 200:
            raise PriceSourceError(response.status)
        return minute_bars(response.body)


def token_price_url(base: str, network: str, mint: str) -> str:
    path = (
        f"{base}/onchain/simple/networks/{parse.quote(network, safe='')}"
        f"/token_price/{parse.quote(mint, safe='')}"
    )
    query = parse.urlencode(
        {"include_total_reserve_in_usd": "true", "include_inactive_source": "true"}
    )
    return f"{path}?{query}"


def candle_close_before(body: str, due_epoch: int) -> float | None:
    """Close of an hour bar that ended at or before due_epoch. A bar that still contains due_epoch is lookahead."""

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    attributes = data.get("attributes") if isinstance(data, dict) else None
    rows = attributes.get("ohlcv_list") if isinstance(attributes, dict) else None
    if not isinstance(rows, list):
        return None
    closed: list[tuple[int, float]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 5:
            continue
        start = int(row[0])
        if start + 3600 <= due_epoch:
            closed.append((start, float(row[4])))
    if not closed:
        return None
    return max(closed)[1]


def minute_candle_at(body: str, epoch: int) -> tuple[int, float] | None:
    """The (open time, close) of the one minute bar that contains `epoch`. None when no bar does."""

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    attributes = data.get("attributes") if isinstance(data, dict) else None
    rows = attributes.get("ohlcv_list") if isinstance(attributes, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, list) or len(row) < 5:
            continue
        start = int(row[0])
        if start <= epoch < start + 60:
            return start, float(row[4])
    return None


def minute_bars(body: str) -> tuple[MinuteBar, ...]:
    """Every well-formed minute bar in an OHLCV answer, oldest first.

    A row that is short, unparseable or priced at zero is dropped rather than repaired: a bar this
    module cannot read is a bar it does not have.
    """

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return ()
    data = payload.get("data") if isinstance(payload, dict) else None
    attributes = data.get("attributes") if isinstance(data, dict) else None
    rows = attributes.get("ohlcv_list") if isinstance(attributes, dict) else None
    if not isinstance(rows, list):
        return ()
    bars: list[MinuteBar] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 5:
            continue
        try:
            start, open_price, close = int(row[0]), float(row[1]), float(row[4])
        except (TypeError, ValueError):
            continue
        if open_price <= 0 or close <= 0:
            continue
        bars.append(MinuteBar(start=start, open=open_price, close=close))
    return tuple(sorted(bars, key=lambda bar: bar.start))


def parse_token_price(body: str, mint: str) -> SpotPrice:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise PriceSourceError(200) from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    attributes = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(attributes, dict):
        raise PriceSourceError(200)
    prices = attributes.get("token_prices") or {}
    reserves = attributes.get("total_reserve_in_usd") or {}
    if not isinstance(prices, dict):
        raise PriceSourceError(200)
    key = _match(prices, mint)
    if key is None:
        return SpotPrice(price_usd=None, liquidity_usd=None, dead=True, source=SOURCE)
    reserve_map = reserves if isinstance(reserves, dict) else {}
    reserve_key = key if key in reserve_map else _match(reserve_map, mint)
    liquidity = _float(reserve_map.get(reserve_key)) if reserve_key else None
    return SpotPrice(
        price_usd=_float(prices.get(key)),
        liquidity_usd=liquidity,
        dead=liquidity == 0,
        source=SOURCE,
    )


PING_PATH = "/ping"


def ping(api_key: str, tier: str, *, transport: Transport | None = None) -> int:
    """One `/ping` against `tier`'s host: 200 when the key belongs to that tier, 401/403 when it does not.

    Cheap enough to run once at worker start, which is the only place a tier and a key are
    checked against the host they will actually be sent to.
    """

    key = api_key.strip()
    if not key:
        raise ValueError("api_key is required")
    if tier not in {"pro", "demo"}:
        raise ValueError("tier must be pro or demo")
    send = transport or _urllib_transport
    response = send(HttpRequest(url=_base(tier) + PING_PATH, headers=_headers(tier, key)))
    return response.status


def _base(tier: str) -> str:
    return PRO_BASE if tier == "pro" else DEMO_BASE


def _headers(tier: str, api_key: str) -> dict[str, str]:
    name = "x-cg-pro-api-key" if tier == "pro" else "x-cg-demo-api-key"
    return {"accept": "application/json", name: api_key}


def _match(values: dict, mint: str) -> str | None:
    if mint in values:
        return mint
    if mint.lower().startswith("0x"):
        folded = mint.lower()
        for key in values:
            if isinstance(key, str) and key.lower() == folded:
                return key
    return None


def _float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, str) and value.strip().lower() in {"", "null"}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise PriceSourceError(200) from exc


def _urllib_transport(outgoing: HttpRequest) -> HttpResponse:
    req = request.Request(outgoing.url, headers=outgoing.headers, method="GET")
    try:
        with request.urlopen(req, timeout=10) as resp:
            return HttpResponse(status=resp.status, body=resp.read().decode())
    except error.HTTPError as exc:
        exc.read()
        return HttpResponse(status=exc.code, body="")
