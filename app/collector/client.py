"""Low-level async API client for Kidde HomeSafe.

Handles cookie-session login and the location/device/event REST calls. Endpoint URLs
come from ``app.collector.endpoints`` (base URL is ``config.API_BASE_URL``).
"""

import logging
from dataclasses import dataclass
from typing import Any, Literal

import aiohttp

from app.collector.endpoints import KiddeAPIEndpoints

logger = logging.getLogger(__name__)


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
        elif result[item_id] != item:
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
        async with session.post(
            KiddeAPIEndpoints.LOGIN, json=payload, allow_redirects=False
        ) as response:
            if 400 <= response.status < 500 and response.status != 408:
                raise KiddeClientAuthError(f"HTTP {response.status}")
            _refuse_redirect(response)
            response.raise_for_status()
            cookies = {c.key: c.value for c in response.cookies.values()}
            if not cookies:
                raise KiddeClientAuthError("the login returned no session cookie")
            return cls(session, cookies, fresh=True)

    async def _request(self, url: str, method: Literal["GET", "POST"] = "GET") -> Any:
        """Make an authenticated request against a fully-qualified URL."""
        async with self._session.request(
            method, url, cookies=self.cookies, allow_redirects=False
        ) as response:
            if response.status in (401, 403):
                raise KiddeClientAuthError
            _refuse_redirect(response)
            response.raise_for_status()
            if response.status == 204:
                return None
            return await response.json()

    async def get_data(
        self, get_devices: bool = True, get_events: bool = True
    ) -> KiddeDataset:
        """Refresh the dataset of locations, devices, and (optionally) events.

        A location whose devices cannot be fetched costs its own devices: the others are
        returned, with ``complete`` False. When no location answers and one refuses the
        session, it is an expired one and raises KiddeClientAuthError, as a refused location
        list does.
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
        if refused and refused + failed == len(locations):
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
