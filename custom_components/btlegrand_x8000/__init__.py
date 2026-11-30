"""The Bticino X8000 integration."""

import asyncio
import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
# Import the correct exception that blocks the restart loop
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .api import (
    RateLimitError,
    X8000Api,
    failure_signature,
    mask_plant_id,
    redact_url,
)
from .const import (
    C2C_RETRY_DELAYS,
    C2C_SLOW_RETRY,
    C2C_SUBSCRIBE_SPACING,
    C2C_UNAVAILABLE_STATUS,
    CONF_POLLING_ALGORITHM,
    LEGACY_SMART_POLLING_UNIQUE_ID,
    DOMAIN,
    LEGACY_ISSUE_C2C_UNAVAILABLE,
    WEBHOOK_ID,
)
from .coordinator import X8000Coordinator
from .polling import migrated_polling_options
from .webhook import X8000WebhookHandler

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.CLIMATE, 
    Platform.SENSOR, 
    Platform.SELECT, 
    Platform.NUMBER, 
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.BINARY_SENSOR,
]

def _plant_labels(entry: ConfigEntry, plant_ids) -> dict[str, str]:
    """Map every plant id in ``plant_ids`` to its log label (single source).

    entry.data stores no plant name (only the thermostats under each plant),
    so a plant is named after its selected thermostats, e.g.
    "plant with Living, Office"; a plant without any thermostat name falls
    back to a masked id. Full plant ids are never printed at INFO and above.
    """
    names: dict[str, list[str]] = {}
    for plant_data in entry.data.get("selected_thermostats", []):
        for plant_id, thermo in plant_data.items():
            if thermo.get("name"):
                names.setdefault(plant_id, []).append(thermo["name"])
    return {
        plant_id: (
            f"plant with {', '.join(sorted(names[plant_id]))}"
            if names.get(plant_id)
            else mask_plant_id(plant_id)
        )
        for plant_id in plant_ids
    }


async def _async_subscribe_c2c_plants(api, coordinator, plant_ids, webhook_url, labels):
    """Attempt the C2C subscription for each plant.

    Returns the set of plant_ids that still failed (exception or a status that
    is neither 200/201 nor 409-already-active). Logs per plant on transitions
    only: the first failure (or a different one) at WARNING, the same failure
    again at DEBUG, the success after a failure once at INFO. A 404 (C2C not
    available for the account) is logged once per account by
    _schedule_c2c_retry, so per plant it stays at DEBUG. The last failure per
    plant is kept on ``coordinator.c2c_failures``. Plants are named by
    ``labels`` (plant_id -> label), never by id at INFO and above.

    POSTs are spaced by C2C_SUBSCRIBE_SPACING. A rate limit (429 or Front Door
    block) puts the coordinator in Cool Down and stops here: the plants not
    yet tried stay pending for the retry, which waits for the Cool Down.
    """
    failed = set()
    ordered = sorted(plant_ids)
    for index, plant_id in enumerate(ordered):
        label = labels.get(plant_id) or mask_plant_id(plant_id)
        if index:
            await asyncio.sleep(C2C_SUBSCRIBE_SPACING)
            if coordinator.c2c_unloading:
                failed.update(ordered[index:])
                return failed
        try:
            response = await api.set_subscribe_c2c_notifications(
                plant_id, {"EndPointUrl": webhook_url}
            )
            status = response.get("status_code")
            if status in (200, 201, 409):
                was_failing = coordinator.c2c_failures.pop(plant_id, None)
                _LOGGER.info(
                    "C2C subscription %s for %s%s",
                    "already active (409)" if status == 409 else "registered",
                    label,
                    f" (recovered from {was_failing})" if was_failing else "",
                )
                continue
            signature = f"HTTP {status}"
        except RateLimitError as err:
            # Further POSTs would only extend the block: stop, Cool Down.
            coordinator.c2c_failures[plant_id] = failure_signature(err)
            failed.update(ordered[index:])
            coordinator.enter_cool_down(str(err))
            return failed
        except Exception as err:  # noqa: BLE001 - never stop setup on a plant
            signature = failure_signature(err)
        failed.add(plant_id)
        repeated = coordinator.c2c_failures.get(plant_id) == signature
        coordinator.c2c_failures[plant_id] = signature
        _LOGGER.log(
            logging.DEBUG if repeated or signature == _C2C_UNAVAILABLE else logging.WARNING,
            "C2C subscription failed for %s: %s",
            label,
            signature,
        )
    return failed


# Failure signature (see api.failure_signature) of a subscription refused
# because C2C is not available for the account.
_C2C_UNAVAILABLE = f"HTTP {C2C_UNAVAILABLE_STATUS}"


def _delete_legacy_c2c_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the 'C2C not available' repair issue left by 1.5.18-1.5.19.

    Those versions created it with ``is_persistent=True``, so it survives in
    Home Assistant's issue registry after the code creating it is gone (1.5.20:
    the 404 is on Legrand's side and the user cannot fix it; the one-time
    WARNING stays). Deleting an issue that does not exist is a no-op
    (homeassistant/helpers/issue_registry.py, async_delete_issue), so this runs
    at every setup. It can go once no install upgrades from 1.5.18-1.5.19
    (e.g. two minor releases after 1.5.20), together with
    LEGACY_ISSUE_C2C_UNAVAILABLE.
    """
    ir.async_delete_issue(
        hass, DOMAIN, f"{LEGACY_ISSUE_C2C_UNAVAILABLE}_{entry.entry_id}"
    )


def _c2c_unavailable(coordinator, pending) -> bool:
    """True when every pending plant last failed with the 'not available' 404."""
    return bool(pending) and all(
        coordinator.c2c_failures.get(plant_id) == _C2C_UNAVAILABLE for plant_id in pending
    )


def _schedule_c2c_retry(
    hass, entry, api, coordinator, webhook_url, pending, attempt, deferred=False
):
    """Schedule a delayed retry of the C2C subscription for the failed plants.

    Self-reschedules with backoff (C2C_RETRY_DELAYS) until no plant is left;
    once the backoff is exhausted it keeps retrying every C2C_SLOW_RETRY until
    success or unload, so push comes back by itself after a long Legrand-side
    fault. The switch to slow mode is logged once; slow-mode attempts log at
    DEBUG. While the coordinator is in Cool Down (rate-limited) the retry is
    deferred without consuming an attempt, to avoid feeding the ban counter.
    The pending timer is stored on the coordinator so unload can cancel it.
    ``deferred`` marks a reschedule from that Cool Down path: its "Scheduled"
    line is DEBUG, since it repeats every delay for the whole Cool Down.
    When every pending plant was refused with C2C_UNAVAILABLE_STATUS, the C2C
    service is off for the account: one WARNING and straight to slow mode,
    since fast retries cannot fix an unavailable service and only waste calls.
    Both WARNINGs are transition-only: the first needs attempt < len (a deferral
    keeps attempt >= len), the second is skipped while ``deferred``.
    """
    if coordinator.c2c_unloading:
        return
    if attempt < len(C2C_RETRY_DELAYS) and _c2c_unavailable(coordinator, pending):
        _LOGGER.warning(
            "C2C notifications not available for this account (%s on subscription). "
            "Polling only; retrying the subscription every %s.",
            _C2C_UNAVAILABLE,
            timedelta(seconds=C2C_SLOW_RETRY),
        )
        attempt = len(C2C_RETRY_DELAYS)
    elif attempt == len(C2C_RETRY_DELAYS) and not deferred:
        _LOGGER.warning(
            "C2C subscription still failing for %s plant(s) after %s retries. Push "
            "notifications off (polling still active); retrying every %s until it succeeds.",
            len(pending),
            attempt,
            timedelta(seconds=C2C_SLOW_RETRY),
        )
    slow = attempt >= len(C2C_RETRY_DELAYS)
    delay = C2C_SLOW_RETRY if slow else C2C_RETRY_DELAYS[attempt]
    progress_level = logging.DEBUG if slow else logging.INFO
    schedule_level = logging.DEBUG if deferred else progress_level

    async def _retry(_now=None):
        """Run one C2C subscription attempt for the plants still pending.

        Deferred while a Cool Down is active; re-arms the backoff for the
        plants that fail again, and never arms a timer during unload.
        """
        coordinator.c2c_retry_unsub = None
        if coordinator.c2c_unloading:
            return
        if getattr(coordinator, "in_cool_down", False):
            # DEBUG: entering Cool Down already logged a WARNING; this check
            # repeats every retry delay until the Cool Down ends.
            _LOGGER.log(
                logging.DEBUG,
                "C2C retry deferred: Rate Limit (Cool Down) active for %s plant(s).",
                len(pending),
            )
            _schedule_c2c_retry(
                hass, entry, api, coordinator, webhook_url, pending, attempt,
                deferred=True,
            )
            return
        _LOGGER.log(
            progress_level,
            "Retrying C2C subscription (attempt %s) for %s plant(s)...",
            attempt + 1,
            len(pending),
        )
        still_failed = await _async_subscribe_c2c_plants(
            api, coordinator, pending, webhook_url, _plant_labels(entry, pending)
        )
        # The entry may have started unloading while the attempt was in
        # flight: unload cancels only a pending timer, so do not arm a new one.
        if coordinator.c2c_unloading:
            return
        if still_failed:
            _schedule_c2c_retry(
                hass, entry, api, coordinator, webhook_url, still_failed, attempt + 1
            )
        else:
            coordinator.c2c_slow_retry_plan = None
            _LOGGER.info("All C2C subscriptions registered successfully after retry.")

    coordinator.c2c_retry_unsub = async_call_later(hass, delay, _retry)
    # The paced budget reserves the slow retries still due today: one call per
    # pending plant every C2C_SLOW_RETRY from the next attempt. Fast retries
    # are few and early, so they are not reserved (they show in the count).
    coordinator.c2c_slow_retry_plan = (
        (dt_util.utcnow() + timedelta(seconds=delay), len(pending)) if slow else None
    )
    _LOGGER.log(
        schedule_level,
        "Scheduled C2C subscription retry in %ss for %s plant(s).", delay, len(pending)
    )


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate a config entry to the current version.

    1.1 -> 1.2: the Smart Energy Saving switch becomes a select. The old bool
    option maps to the algorithm (False -> off, True or missing -> tiered) and
    is dropped; the orphaned switch is removed from the entity registry (the
    platforms are set up after the migration, so it is not re-added). A newer
    major version (downgrade) is refused.
    """
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        options = migrated_polling_options(entry.options)
        registry = er.async_get(hass)
        switch_id = registry.async_get_entity_id(
            "switch", DOMAIN,
            f"{DOMAIN}_{LEGACY_SMART_POLLING_UNIQUE_ID}_{entry.entry_id}",
        )
        if switch_id:
            registry.async_remove(switch_id)
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
        _LOGGER.info(
            "Migrated config entry to version 1.2 (Smart Energy Saving: %s)",
            options[CONF_POLLING_ALGORITHM],
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Bticino X8000 from a config entry."""
    
    integration = await async_get_integration(hass, DOMAIN)
    _LOGGER.info(
        "Setting up Legrand/Bticino Smarther integration (version %s)",
        integration.version,
    )

    # 1. Initialize API
    api = X8000Api(hass, dict(entry.data))

    # 2. Initialize Coordinator
    coordinator = X8000Coordinator(hass, api, entry)

    # 2a. Load the notification texts (configured language) into HA's cache,
    # so the coordinator can word its notifications synchronously.
    await coordinator.async_load_texts()

    # 2b. Load persisted API usage stats BEFORE the first refresh.
    # Doing this synchronously (awaited) prevents a startup race where the
    # fire-and-forget load overwrote counter increments made by the first
    # update cycle (the load replaces self.usage_stats wholesale).
    await api.async_load_usage_data()

    # 3. First Refresh (Sequential) with Fault Tolerance
    # We must catch ConfigEntryNotReady.
    # The method async_config_entry_first_refresh() raises ConfigEntryNotReady 
    # if the update fails. If we don't catch it, HA will retry setup endlessly.
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady as ex:
        # We allow the setup to finish even if the API is down/banned.
        # This keeps the coordinator alive (with its 60 min timer) and prevents
        # Home Assistant from restarting the integration every minute.
        _LOGGER.warning(
            "Initial setup failed (Rate Limit active). "
            "Integration forced to load in 'Unavailable' state to maintain Cool Down timer. "
            "Error: %s", 
            ex
        )

    # 4. Store coordinator
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator
    # Holder for a pending C2C-subscription retry timer (see _schedule_c2c_retry)
    # and the last C2C failure per plant (transition logging).
    coordinator.c2c_retry_unsub = None
    coordinator.c2c_failures = {}
    # Set at the start of unload; stops any C2C retry from re-arming.
    coordinator.c2c_unloading = False
    # Cleanup of the repair issue left by 1.5.18-1.5.19; a no-op once it is
    # gone (see the helper).
    _delete_legacy_c2c_issue(hass, entry)

    # 5. Register Webhook Handler (Home Assistant Side)
    # This is local, so we can do it even if banned.
    webhook_handler = X8000WebhookHandler(hass, WEBHOOK_ID)
    await webhook_handler.async_register_webhook()

    # 6. Subscribe to C2C Notifications (Legrand Side)
    if "selected_thermostats" in entry.data:
        plant_ids = set()
        for plant_data in entry.data["selected_thermostats"]:
            p_id = list(plant_data.keys())[0]
            plant_ids.add(p_id)
        
        base_url = entry.data.get("external_url", "").rstrip("/")
        # WEBHOOK_ID is now dynamic from const.py (f"{DOMAIN}_webhook")
        webhook_url = f"{base_url}/api/webhook/{WEBHOOK_ID}"

    # Already banned (Cool Down Mode): the initial refresh hit a rate limit,
    # so the POSTs would fail too and extend the ban. Do not call now; arm the
    # retry, which defers while the Cool Down lasts and subscribes after it.
    if "selected_thermostats" in entry.data and getattr(coordinator, "in_cool_down", False):
        _LOGGER.warning(
            "C2C subscription deferred: Rate Limit (Cool Down Mode) active."
        )
        _schedule_c2c_retry(hass, entry, api, coordinator, webhook_url, plant_ids, 0)

    elif "selected_thermostats" in entry.data:
        _LOGGER.info(
            "Registering C2C subscriptions for %s plants to URL: %s",
            len(plant_ids),
            redact_url(webhook_url),
        )

        # We attempt subscription even if the initial refresh failed.
        failed = await _async_subscribe_c2c_plants(
            api, coordinator, plant_ids, webhook_url, _plant_labels(entry, plant_ids)
        )
        if failed:
            # Transient cloud failure (e.g. HTTP 500): retry in the background
            # with backoff instead of leaving the plant unsubscribed until the
            # next manual reload.
            _schedule_c2c_retry(hass, entry, api, coordinator, webhook_url, failed, 0)

    # 7. Forward setup to platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Configured thermostats, not coordinator.data: the latter is empty when
    # the first refresh failed, which made the line report 0 devices.
    device_count = len(entry.data.get("selected_thermostats", []))
    _LOGGER.info(
        "Legrand/Bticino Smarther X8000 integration setup completed. Loaded %d devices.",
        device_count,
    )

    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow deleting a device from the UI only if it is orphaned.

    After a device re-selection (reconfigure_devices) the de-selected
    thermostats are no longer recreated and show as "unavailable". This lets
    the user remove such a device with one click. Devices that are still
    selected - and the shared service device (identified by the entry id) -
    are never removable, so an accidental deletion of an active device is
    rejected.
    """
    selected_ids = {
        list(plant_data.values())[0].get("id")
        for plant_data in config_entry.data.get("selected_thermostats", [])
        if list(plant_data.values())[0].get("id")
    }
    for domain, identifier in device_entry.identifiers:
        if domain != DOMAIN:
            continue
        # Shared service device (DOMAIN, entry_id): never removable.
        if identifier == config_entry.entry_id:
            return False
        # Active thermostat (DOMAIN, topology_id): still selected -> keep.
        if identifier in selected_ids:
            return False
    return True


def _cancel_c2c_retry(coordinator) -> None:
    """Cancel the pending C2C-subscription retry timer, if any."""
    unsub = getattr(coordinator, "c2c_retry_unsub", None)
    if unsub:
        unsub()
        coordinator.c2c_retry_unsub = None
    coordinator.c2c_slow_retry_plan = None


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    # Flag first: a C2C retry already awaiting the cloud resumes during the
    # awaits below and must not arm a new timer that nothing would cancel.
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None:
        coordinator.c2c_unloading = True
        _cancel_c2c_retry(coordinator)

    webhook_handler = X8000WebhookHandler(hass, WEBHOOK_ID)
    await webhook_handler.async_remove_webhook()

    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)
        # Notifications are in memory and their transition state restarts
        # empty on reload, so dismiss them now.
        if coordinator is not None:
            coordinator.dismiss_notifications()
    # Belt and braces: cancel again anything armed during the awaits above.
    if coordinator is not None:
        _cancel_c2c_retry(coordinator)
        if not unload_ok:
            # The entry stays loaded: let future C2C retries run again.
            coordinator.c2c_unloading = False

    return unload_ok