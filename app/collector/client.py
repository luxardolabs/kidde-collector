"""Low-level async API client for Kidde HomeSafe.

Handles cookie-session login and the location/device/event REST calls. Endpoint URLs
come from ``app.collector.endpoints`` (base URL is ``config.API_BASE_URL``).
"""

import contextlib
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from typing import Any, Literal

import aiohttp
from aiohttp.http_exceptions import HttpProcessingError

from app.collector.endpoints import KiddeAPIEndpoints

logger = logging.getLogger(__name__)

# The largest answer read, decompressed: a home's records are a few kilobytes, a small compressed
# answer can unpack to more than the host has, and parsed JSON takes many times its text.
MAX_ANSWER_BYTES = 1024 * 1024


class KiddeAnswerError(ValueError):
    """An answer this collector cannot read. Its text quotes no more of the answer than its
    media type."""


@contextlib.asynccontextmanager
async def _exchange(
    session: aiohttp.ClientSession, method: str, url: str, **kwargs: Any
) -> AsyncIterator[aiohttp.ClientResponse]:
    """Send one request, following no redirect.

    aiohttp's error for an answer that is not valid HTTP quotes the bytes it could not parse,
    and its error for one cut off in the headers holds the headers so far: in a login's answer,
    the session cookie. Each is replaced by one that names the fault alone, raised outside the
    handler so that no traceback carries the original.
    """
    try:
        async with session.request(
            method, url, allow_redirects=False, **kwargs
        ) as response:
            yield response
            return
    except aiohttp.ClientError as e:
        if isinstance(e.__cause__, HttpProcessingError):
            fault = f"is not valid HTTP ({type(e.__cause__).__name__})"
        elif isinstance(e, aiohttp.ServerDisconnectedError) and not isinstance(
            e.message, str
        ):
            fault = "was cut off in its headers"
        else:
            raise
    raise KiddeAnswerError(f"the answer {fault}")


async def _read_json(response: aiohttp.ClientResponse) -> Any:
    """The answer's JSON, or None for an empty body. Raises KiddeAnswerError for any other."""
    content_type = response.headers.get("Content-Type", "").lower()
    media_type = content_type.partition(";")[0].strip()
    if media_type != "application/json" and not media_type.endswith("+json"):
        raise KiddeAnswerError(
            f"the answer is {media_type[:80] or 'untyped'}, not JSON"
        )
    body = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        body += chunk
        if len(body) > MAX_ANSWER_BYTES:
            raise KiddeAnswerError(f"the answer is over {MAX_ANSWER_BYTES} bytes")
    if not body.strip():
        return None
    try:
        return json.loads(body)
    except RecursionError, ValueError:
        fault = "the answer is not readable JSON"
    raise KiddeAnswerError(fault)


def sendable_cookies(cookies: dict[str, str]) -> dict[str, str]:
    """The cookies a request can carry: the standard library refuses some names and values
    a server may set, and one of those would fail every request made with it."""
    sendable = {}
    for name, value in cookies.items():
        # swallowed-exceptions: the caller compares the result with what it passed and acts
        # on a cookie that was left out. (added 2026-12-30)
        with contextlib.suppress(CookieError):
            SimpleCookie()[name] = value
            sendable[name] = value
    return sendable


def _differ(one: dict[str, Any], other: dict[str, Any]) -> bool:
    """Whether two records differ; two nested too deep to compare count as different."""
    try:
        return one != other
    except RecursionError:
        return True


def _dict_by_ids(
    items: list[dict[str, Any]], kind: str
) -> tuple[dict[int, dict[str, Any]], bool]:
    """Index items by their integer ``id``; also return whether every item is in the index.

    A record with no usable id, or a second, different record under an id already taken,
    costs that record alone. It is logged by id only: a record holds serials and labels.
    """
    result: dict[int, dict[str, Any]] = {}
    complete = True
    for item in items:
        # swallowed-exceptions: the record is logged below and left out, and the False return
        # keeps the heartbeat from vouching for the cycle. (added 2026-12-24)
        try:
            item_id = int(item["id"])
        except KeyError, OverflowError, TypeError, ValueError:
            item_id = None
        if item_id is None:
            logger.error("Skipping a Kidde %s record with no usable id", kind)
            complete = False
        elif item_id not in result:
            result[item_id] = item
        elif _differ(result[item_id], item):
            logger.error(
                "Kidde sent two different %s records with id %d; keeping the first",
                kind,
                item_id,
            )
            complete = False
    return result, complete


def _require_list(body: Any, kind: str) -> list[dict[str, Any]]:
    """The response body, which Kidde sends as a list: an empty one means there are none."""
    if not isinstance(body, list):
        raise TypeError(
            f"Kidde answered the {kind} request with {type(body).__name__}, not a list"
        )
    return body


class KiddeClientAuthError(Exception):
    """Exception to indicate an authentication error."""


class KiddeLoginRejectedError(KiddeClientAuthError):
    """Kidde refused the configured credentials: a login, not an expired session.

    Each attempt is a failed login against the owner's account, so the poller backs off on
    this one (config.LOGIN_BACKOFF_*) before logging in again.
    """


def _refuse_redirect(response: aiohttp.ClientResponse) -> None:
    """Raise on a 3xx: requests are sent with ``allow_redirects=False``.

    A followed 307/308 re-sends the request body (the login's email and password) to
    whatever host the Location names, plain http included.
    """
    if 300 <= response.status < 400:
        raise aiohttp.ClientResponseError(
            response.request_info,
            response.history,
            status=response.status,
            message="refusing to follow a redirect from the Kidde API",
            headers=response.headers,
        )


@dataclass(frozen=True)
class KiddeDataset:
    """Dataset of locations, devices, and events returned from ``get_data()``.

    Attributes
    ----------
    locations : dict[int, dict[str, Any]]
        Location data, keyed by id.
    devices : dict[int, dict[str, Any]] | None
        Device data, keyed by id. None if not requested.
    events : dict[int, dict[str, Any]] | None
        Event data, keyed by id. None if not requested.
    complete : bool
        False when a location's devices could not be fetched or a location or device record
        was left out: what is here is sound, but it does not cover every detector.
    """

    locations: dict[int, dict[str, Any]]
    devices: dict[int, dict[str, Any]] | None
    events: dict[int, dict[str, Any]] | None
    complete: bool = True


class KiddeClient:
    """API Client for Kidde HomeSafe — issues requests through a shared, long-lived session."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        cookies: dict[str, str],
        *,
        fresh: bool = False,
    ) -> None:
        self._session = session
        self.cookies = cookies
        # Whether the cookies come from a login just made, not from the cache: a refusal of
        # these is no expired session, and logging in again would only repeat it.
        self.fresh = fresh

    @classmethod
    async def from_login(
        cls, session: aiohttp.ClientSession, email: str, password: str
    ) -> KiddeClient:
        """Create a client from a login (POST /auth/login), storing the session cookies.

        Raises KiddeClientAuthError on any 4xx but 408 (a timeout): 400/422 (a malformed
        login), 423 (a locked account) and 429 (throttling) are refusals as much as 401 is,
        and repeating the login each cycle makes them worse.
        """
        payload = {"email": email, "password": password}
        async with _exchange(
            session, "POST", KiddeAPIEndpoints.LOGIN, json=payload
        ) as response:
            if 400 <= response.status < 500 and response.status != 408:
                raise KiddeClientAuthError(f"HTTP {response.status}")
            _refuse_redirect(response)
            response.raise_for_status()
            sent = {c.key: c.value for c in response.cookies.values()}
            cookies = sendable_cookies(sent)
            if len(cookies) < len(sent):
                logger.warning(
                    "Kidde set %d cookie(s) that cannot be sent back; using the others",
                    len(sent) - len(cookies),
                )
            if not cookies:
                raise KiddeClientAuthError("the login returned no session cookie")
            return cls(session, cookies, fresh=True)

    async def _request(self, url: str, method: Literal["GET", "POST"] = "GET") -> Any:
        """Make an authenticated request against a fully-qualified URL."""
        async with _exchange(
            self._session, method, url, cookies=self.cookies
        ) as response:
            if response.status in (401, 403):
                raise KiddeClientAuthError
            _refuse_redirect(response)
            response.raise_for_status()
            if response.status == 204:
                return None
            return await _read_json(response)

    async def get_data(
        self, get_devices: bool = True, get_events: bool = True
    ) -> KiddeDataset:
        """Refresh the dataset of locations, devices, and (optionally) events.

        A location whose devices cannot be fetched costs its own devices: the others are
        returned, with ``complete`` False. A session every location refuses is an expired
        one and raises KiddeClientAuthError, as a refused location list does.
        """
        locations, complete = _dict_by_ids(
            _require_list(await self._request(KiddeAPIEndpoints.LOCATIONS), "location"),
            "location",
        )
        devices = events = None
        if get_devices:
            devices, devices_complete = await self._get_devices(locations)
            complete = complete and devices_complete
        if get_events:
            events = await self._get_events(locations)
        return KiddeDataset(locations, devices, events, complete)

    async def _get_devices(
        self, locations: dict[int, dict[str, Any]]
    ) -> tuple[dict[int, dict[str, Any]], bool]:
        """Fetch every location's devices; also return whether none was left out."""
        devices_list: list[dict[str, Any]] = []
        refused = failed = 0
        for location_id in locations:
            url = KiddeAPIEndpoints.LOCATION_DEVICES.format(
                location_id=int(location_id)
            )
            # swallowed-exceptions: one location's failure is logged and the others are still
            # fetched; the False return keeps the heartbeat from vouching for the
            # cycle. (added 2026-12-24)
            try:
                devices_list.extend(_require_list(await self._request(url), "device"))
            except KiddeClientAuthError:
                refused += 1
                logger.exception(
                    "Kidde refused the devices of location %d (401/403)", location_id
                )
            except (aiohttp.ClientError, TimeoutError, TypeError, ValueError) as e:
                failed += 1
                logger.exception(
                    "Devices of location %d not fetched (%s: %s)",
                    location_id,
                    type(e).__name__,
                    e,
                )
        if locations and refused == len(locations):
            raise KiddeClientAuthError
        devices, complete = _dict_by_ids(devices_list, "device")
        return devices, complete and not refused and not failed

    async def _get_events(
        self, locations: dict[int, dict[str, Any]]
    ) -> dict[int, dict[str, Any]] | None:
        """Fetch every location's events, or None if the feed fails or is malformed.

        Events are never written to InfluxDB, so a bad feed (a refused request, a missing
        envelope) costs the events and never the devices. An expired session is caught by
        the next cycle's location request.
        """
        try:
            events_list: list[dict[str, Any]] = []
            for location_id in locations:
                response = await self._request(
                    KiddeAPIEndpoints.LOCATION_EVENTS.format(
                        location_id=int(location_id)
                    )
                )
                events_list.extend((response or {}).get("events", []))
            return _dict_by_ids(events_list, "event")[0]
        # swallowed-exceptions: the failed feed is logged and the cycle goes on to
        # write the devices, the only thing this collector stores. (added 2026-10-22)
        except (
            KiddeClientAuthError,
            aiohttp.ClientError,
            AttributeError,
            TimeoutError,
            TypeError,
            ValueError,
        ) as e:
            logger.warning(
                "Ignoring a failed Kidde events feed (%s: %s)", type(e).__name__, e
            )
            return None
