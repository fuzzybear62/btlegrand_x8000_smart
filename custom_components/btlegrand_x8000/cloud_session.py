"""The one aiohttp session used for every call to the Legrand cloud.

The Legrand cloud (API host and auth host) sets the cookies ``dtCookie`` and
``My_prod_session`` on every response. When aiohttp sends them back, the Azure
Front Door in front of the API answers 403 "Request blocked" from the second
call on (measured 29-11: cookie jar kept -> 200, 403, 403; DummyCookieJar ->
200, 200, 200, connection reuse irrelevant). Home Assistant's shared session
(``async_get_clientsession``) keeps cookies for the whole HA process, so the
block survived integration reloads. This module owns a session that never
stores nor sends cookies; ``api.py`` and ``auth.py`` both get it here, so the
rule lives in one place.
"""

import aiohttp
from homeassistant.const import EVENT_HOMEASSISTANT_CLOSE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .const import DOMAIN

# hass.data key of the session. Kept apart from hass.data[DOMAIN], which maps
# entry_id -> coordinator.
DATA_CLOUD_SESSION = f"{DOMAIN}_cloud_session"


@callback
def async_get_cloud_session(hass: HomeAssistant) -> aiohttp.ClientSession:
    """Return the cookie-less Legrand cloud session, created on first use.

    One session per HA instance, cached in ``hass.data`` and shared by the
    config flow (no config entry set up yet), every config entry and the token
    refresh. ``async_create_clientsession`` keeps HA's connector, TLS context
    and User-Agent. ``auto_cleanup=False`` because HA's auto cleanup would tie
    the session to the config entry being set up when it is first created and
    detach it on that entry's unload while it stays cached for the others;
    instead it is detached on HA close, as HA does for its own shared session.

    Must run in the event loop.
    """
    session: aiohttp.ClientSession | None = hass.data.get(DATA_CLOUD_SESSION)
    if session is None:
        session = async_create_clientsession(
            hass, auto_cleanup=False, cookie_jar=aiohttp.DummyCookieJar()
        )
        hass.data[DATA_CLOUD_SESSION] = session

        @callback
        def _async_detach(_event: Event) -> None:
            """Release the session on HA close (the connector is HA's)."""
            hass.data.pop(DATA_CLOUD_SESSION, None)
            session.detach()

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, _async_detach)
    return session
