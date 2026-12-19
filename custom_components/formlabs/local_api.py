"""Client for a PreForm Server on the local network (Formlabs Local API).

The cloud Developer API does not report a live status for every model. A
PreForm Server talks to printers directly and does, so it can be used as an
optional second source. The Local API has no authentication: keep its port
reachable only from trusted hosts.
"""
from __future__ import annotations

from typing import Any

import aiohttp


class PreFormServerError(Exception):
    pass


class PreFormServerApi:
    def __init__(self, session: aiohttp.ClientSession, base_url: str) -> None:
        self._session = session
        self._base = base_url.rstrip("/")

    async def _request(
        self, method: str, path: str, json: dict[str, Any] | None = None, timeout: float = 15
    ) -> Any:
        try:
            async with self._session.request(
                method,
                f"{self._base}{path}",
                json=json,
                headers={"Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise PreFormServerError(f"PreForm Server error {resp.status}: {text[:300]}")
                return await resp.json(content_type=None)
        except PreFormServerError:
            raise
        except Exception as err:
            raise PreFormServerError(f"PreForm Server unreachable: {err}") from err

    async def async_get_info(self) -> dict[str, Any]:
        data = await self._request("GET", "/v1/")
        return data if isinstance(data, dict) else {}

    async def async_list_devices(self) -> list[dict[str, Any]]:
        """Real (non-virtual) devices the server currently knows."""
        data = await self._request("GET", "/v1/device/list/")
        devices = data.get("devices") if isinstance(data, dict) else None
        if not isinstance(devices, list):
            return []
        return [
            d
            for d in devices
            if isinstance(d, dict) and str(d.get("connection_type", "")).upper() != "VIRTUAL"
        ]

    async def async_discover(self, printer: str, timeout_seconds: int = 8) -> None:
        """Ask the server to connect to one printer by IP address or serial name."""
        await self._request(
            "POST",
            "/v1/device/discover/",
            json={"printer": printer, "timeout_seconds": timeout_seconds},
            timeout=timeout_seconds + 10,
        )
