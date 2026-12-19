from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import FormlabsApi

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
    def __init__(self, hass: HomeAssistant, api: FormlabsApi) -> None:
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

    async def _async_fill_live_status(self, serial: str, printer: dict[str, Any]) -> None:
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
            by_serial: dict[str, dict[str, Any]] = {}

            for p in printers:
                serial = p.get("serial")
                if not serial:
                    _LOGGER.debug("Skipping printer without serial: keys=%s", list(p.keys()))
                    continue
                await self._async_fill_live_status(str(serial), p)
                by_serial[str(serial)] = p

            return {"printers_by_serial": by_serial}

        except Exception as err:
            raise UpdateFailed(str(err)) from err
