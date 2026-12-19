from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import FormlabsApi
from .local_api import PreFormServerApi

import logging

_LOGGER = logging.getLogger(__name__)

# Print-run statuses that mean a job is on the printer right now.
_RUN_TO_PRINTER_STATUS: dict[str, str] = {
    "PREPRINT": "PRINTING",
    "PREHEAT": "PRINTING",
    "PRECOAT": "PRINTING",
    "PRINTING": "PRINTING",
    "POSTCOAT": "PRINTING",
    "PAUSING": "PAUSED",
    "PAUSED": "PAUSED",
    "ABORTING": "ABORTING",
    "ERROR": "ERROR",
    "WAITING_FOR_RESOLUTION": "WAITING_FOR_RESOLUTION",
}

# Events are only fetched for diagnostics: once every N polls (N * 30 s).
_EVENTS_EVERY_N_POLLS = 10

# Local PreForm Server: retry connecting to a missing printer every N polls,
# and keep the last local reading for N polls if the server stops answering,
# so a short outage does not look like the end of a print.
_LOCAL_DISCOVER_EVERY_N_POLLS = 4
_LOCAL_GRACE_POLLS = 6
# Idle readings needed before a print start counts as "seen from the start".
_LOCAL_IDLE_POLLS_FOR_START = 2

_RUN_DIAG_KEYS = (
    "guid",
    "name",
    "status",
    "print_started_at",
    "print_finished_at",
    "created_at",
    "currently_printing_layer",
    "layer_count",
    "estimated_time_remaining_ms",
    "elapsed_duration_ms",
    "print_intent",
)
_EVENT_DIAG_KEYS = ("id", "type", "type_label", "action", "message", "created_at")


def _trim_run(run: Any) -> Any:
    if not isinstance(run, dict):
        return run
    return {k: run.get(k) for k in _RUN_DIAG_KEYS if k in run}


def _trim_event(event: Any) -> Any:
    if not isinstance(event, dict):
        return event
    out = {k: event.get(k) for k in _EVENT_DIAG_KEYS if k in event}
    run = event.get("print_run")
    if isinstance(run, dict):
        out["print_run"] = {k: run.get(k) for k in ("guid", "name", "status")}
    return out


def _has_live_status(printer: dict[str, Any]) -> bool:
    """True when /printers/ itself tells us what the printer is doing."""
    ps = printer.get("printer_status")
    if not isinstance(ps, dict):
        return False
    if isinstance(ps.get("current_print_run"), dict):
        return True
    status = ps.get("status")
    return status is not None and str(status).upper() not in ("", "UNKNOWN")


def _active_run(prints: list[Any]) -> dict[str, Any] | None:
    for run in prints:
        if not isinstance(run, dict):
            continue
        status = str(run.get("status") or "").upper()
        if status in _RUN_TO_PRINTER_STATUS and not run.get("print_finished_at"):
            return run
    return None


class FormlabsCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(
        self,
        hass: HomeAssistant,
        api: FormlabsApi,
        local: PreFormServerApi | None = None,
        local_addresses: list[str] | None = None,
    ) -> None:
        super().__init__(
            hass,
            logger=_LOGGER,
            name="formlabs",
            update_interval=timedelta(seconds=30),
        )
        self._api = api
        self._polls = 0
        # serial -> last print list that was fetched successfully
        self._last_prints: dict[str, list[Any]] = {}
        # serial -> last trimmed events (diagnostics)
        self._last_events: dict[str, Any] = {}

        # Optional local PreForm Server
        self._local = local
        self._local_addresses = list(local_addresses or [])
        self._local_error: str | None = None
        self._local_last_discover = 0
        # serial -> (device record, poll number it was read at)
        self._local_last: dict[str, tuple[dict[str, Any], int]] = {}
        # serial -> consecutive idle readings
        self._local_idle_polls: dict[str, int] = {}
        # serial -> {"first_seen": datetime, "observed_start": bool}
        self._local_jobs: dict[str, dict[str, Any]] = {}

    async def _async_local_devices(self) -> dict[str, dict[str, Any]]:
        """Devices the local PreForm Server reports, by serial name."""
        if self._local is None:
            return {}

        try:
            devices = await self._local.async_list_devices()
            self._local_error = None
        except Exception as err:
            self._local_error = str(err)[:300]
            devices = []
        else:
            known = {str(d.get("ip_address")) for d in devices} | {str(d.get("id")) for d in devices}
            missing = [a for a in self._local_addresses if a not in known]
            due = (
                self._local_last_discover == 0
                or self._polls - self._local_last_discover >= _LOCAL_DISCOVER_EVERY_N_POLLS
            )
            if missing and due:
                self._local_last_discover = self._polls
                for address in missing:
                    try:
                        await self._local.async_discover(address)
                    except Exception as err:
                        self._local_error = f"discover {address}: {err}"[:300]
                try:
                    devices = await self._local.async_list_devices()
                except Exception as err:
                    self._local_error = str(err)[:300]

        by_serial: dict[str, dict[str, Any]] = {}
        for device in devices:
            if device.get("id") and device.get("is_connected"):
                by_serial[str(device["id"])] = device
                self._local_last[str(device["id"])] = (device, self._polls)

        # Short outage: reuse the last reading for a few polls.
        for serial, (device, seen_at) in self._local_last.items():
            if serial not in by_serial and self._polls - seen_at <= _LOCAL_GRACE_POLLS:
                by_serial[serial] = {**device, "ha_stale_polls": self._polls - seen_at}
        return by_serial

    def _apply_local(self, serial: str, printer: dict[str, Any], device: dict[str, Any]) -> None:
        """Use the local server's reading as the printer's live status."""
        ps = printer["printer_status"]
        now = datetime.now(timezone.utc)

        try:
            remaining_ms = float(device.get("estimated_print_time_remaining_ms") or 0)
        except (TypeError, ValueError):
            remaining_ms = 0.0

        ps["reported_status"] = ps.get("status")
        ps["last_pinged_at"] = now.isoformat()
        if not printer.get("firmware_version") and device.get("firmware_version"):
            printer["firmware_version"] = device["firmware_version"]

        # Consumables, when the cloud has none for this model
        tank_code = device.get("tank_material_code") or None
        if device.get("tank_id"):
            ts = printer.get("tank_status")
            if not isinstance(ts, dict):
                ts = {}
                printer["tank_status"] = ts
            if not isinstance(ts.get("tank"), dict):
                ts["tank"] = {"serial": device["tank_id"], "material": tank_code}

        cs = printer.get("cartridge_status")
        if not cs and isinstance(device.get("cartridge_data"), dict):
            items = []
            for cart_serial, cart in device["cartridge_data"].items():
                if not isinstance(cart, dict) or not cart.get("cartridgeMaterialCode"):
                    continue
                initial = cart.get("cartridgeOriginalVolume_mL")
                dispensed = cart.get("cartridgeEstimatedVolumeDispensed_mL")
                entry: dict[str, Any] = {
                    "serial": cart_serial,
                    "material": cart.get("cartridgeMaterialCode"),
                }
                if isinstance(initial, (int, float)) and initial > 0 and isinstance(dispensed, (int, float)):
                    entry["initial_volume_ml"] = initial
                    entry["volume_dispensed_ml"] = dispensed
                    entry["is_empty"] = initial - dispensed <= 0
                items.append({"cartridge": entry})
            if items:
                printer["cartridge_status"] = items

        if remaining_ms <= 0:
            if remaining_ms == 0:
                self._local_idle_polls[serial] = self._local_idle_polls.get(serial, 0) + 1
            self._local_jobs.pop(serial, None)
            ps["status"] = "IDLE"
            ps["current_print_run"] = None
            return

        job = self._local_jobs.get(serial)
        if job is None:
            job = {
                "first_seen": now,
                "observed_start": self._local_idle_polls.get(serial, 0) >= _LOCAL_IDLE_POLLS_FOR_START,
            }
            self._local_jobs[serial] = job
        self._local_idle_polls[serial] = 0

        run: dict[str, Any] = {
            "guid": None,
            "name": "Print in progress",
            "status": "PRINTING",
            "estimated_time_remaining_ms": int(remaining_ms),
            "source": "local",
        }
        if tank_code:
            run["material"] = tank_code
            prev = printer.get("previous_print_run")
            if isinstance(prev, dict) and prev.get("material") == tank_code and prev.get("material_name"):
                run["material_name"] = prev["material_name"]
        # Elapsed time and progress are only meaningful when the start was seen.
        if job["observed_start"]:
            elapsed_ms = int((now - job["first_seen"]).total_seconds() * 1000)
            run["print_started_at"] = job["first_seen"].isoformat()
            run["elapsed_duration_ms"] = elapsed_ms
            run["estimated_duration_ms"] = elapsed_ms + int(remaining_ms)

        ps["status"] = "PRINTING"
        ps["current_print_run"] = run

    async def _async_fill_live_status(
        self, serial: str, printer: dict[str, Any], local_device: dict[str, Any] | None = None
    ) -> None:
        """Some models (e.g. machine type CLRK-*) report status UNKNOWN and no
        current_print_run on /printers/. For those, look at the printer's
        recent print runs and use a still-running one as the live job."""
        ps = printer.get("printer_status")
        if not isinstance(ps, dict):
            ps = {}
            printer["printer_status"] = ps

        diag: dict[str, Any] = {"status_source": "printers"}
        printer["ha_diagnostics"] = diag

        # Firmware is blank on /printers/ for these models; the last run has it.
        if not printer.get("firmware_version"):
            prev = printer.get("previous_print_run")
            if isinstance(prev, dict) and prev.get("firmware_version"):
                printer["firmware_version"] = prev["firmware_version"]

        if _has_live_status(printer):
            return

        if self._local is not None:
            diag["local_error"] = self._local_error
        if local_device is not None:
            diag["status_source"] = "local"
            diag["local_device"] = local_device
            self._apply_local(serial, printer, local_device)
            return

        try:
            prints = await self._api.async_list_prints(serial)
            self._last_prints[serial] = prints
        except Exception as err:  # keep the last known answer, do not flap
            diag["prints_error"] = str(err)[:300]
            prints = self._last_prints.get(serial, [])
        diag["recent_prints"] = [_trim_run(r) for r in prints[:5]]

        if self._polls % _EVENTS_EVERY_N_POLLS == 1 or serial not in self._last_events:
            try:
                events = await self._api.async_list_events(serial)
                self._last_events[serial] = [_trim_event(e) for e in events[:5]]
            except Exception as err:
                self._last_events[serial] = {"error": str(err)[:300]}
        diag["recent_events"] = self._last_events.get(serial)

        ps["reported_status"] = ps.get("status")
        run = _active_run(prints)
        if run is None:
            diag["status_source"] = "none"
            return

        run = {k: v for k, v in run.items() if k != "parts"}
        ps["current_print_run"] = run
        ps["status"] = _RUN_TO_PRINTER_STATUS[str(run.get("status")).upper()]
        diag["status_source"] = "print_run"

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            self._polls += 1
            printers = await self._api.async_list_printers()
            local_devices = await self._async_local_devices()
            by_serial: dict[str, dict[str, Any]] = {}

            for p in printers:
                serial = p.get("serial")
                if not serial:
                    _LOGGER.debug("Skipping printer without serial: keys=%s", list(p.keys()))
                    continue
                await self._async_fill_live_status(str(serial), p, local_devices.get(str(serial)))
                by_serial[str(serial)] = p

            return {"printers_by_serial": by_serial}

        except Exception as err:
            raise UpdateFailed(str(err)) from err
