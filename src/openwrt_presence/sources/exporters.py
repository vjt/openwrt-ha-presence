"""Source adapter that scrapes prometheus-node-exporter-lua on each AP."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

import aiohttp
import structlog

from openwrt_presence.domain import Mac, NodeName, StationReading

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet

_METRIC_PREFIX = "wifi_station_signal_dbm"
_METRIC_RE = re.compile(
    r"^wifi_station_signal_dbm\{([^}]*)\}\s+(-?\d+(?:\.\d+)?)\s*$",
)
_MAC_RE = re.compile(r'(?:^|,)mac="([^"]+)"')
_IFNAME_RE = re.compile(r'(?:^|,)ifname="([^"]+)"')
_SSID_RE = re.compile(r'(?:^|,)ssid="([^"]*)"')
# Every wifi_network_* line carries the interface and its SSID.
_NETWORK_PREFIX = "wifi_network_"
_NETWORK_RE = re.compile(r"^wifi_network_\w+\{([^}]*)\}")


class ExporterSource:
    """Scrapes /metrics on each AP for wifi_station_signal_dbm."""

    def __init__(
        self,
        node_urls: dict[NodeName, str],
        tracked_macs: AbstractSet[Mac],
        dns_cache_ttl: int = 300,
        tracked_ssids: AbstractSet[str] = frozenset(),
    ) -> None:
        self._node_urls = node_urls
        self._tracked_macs: frozenset[Mac] = frozenset(tracked_macs)
        self._tracked_ssids: frozenset[str] = frozenset(tracked_ssids)
        self._dns_cache_ttl = dns_cache_ttl
        self._connector: aiohttp.TCPConnector | None = None
        self._session: aiohttp.ClientSession | None = None
        self._node_healthy: dict[NodeName, bool] = {}
        self._log: structlog.stdlib.BoundLogger = structlog.get_logger()

    def _get_session(self) -> aiohttp.ClientSession:
        if self._connector is None or self._connector.closed:
            self._connector = aiohttp.TCPConnector(
                ttl_dns_cache=self._dns_cache_ttl,
            )
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=self._connector,
                connector_owner=False,
                timeout=aiohttp.ClientTimeout(total=5),
            )
        return self._session

    async def close(self) -> None:
        """Close the persistent session and connector."""
        if self._session and not self._session.closed:
            await self._session.close()
        if self._connector and not self._connector.closed:
            await self._connector.close()

    async def query(self) -> list[StationReading]:
        """Scrape all APs in parallel and return station readings.

        Only logs on health transitions: when a node becomes unreachable
        or recovers.  Repeated failures for the same node are silent.
        """
        readings: list[StationReading] = []
        session = self._get_session()
        tasks = {
            node: asyncio.create_task(self._scrape_ap(session, node, url))
            for node, url in self._node_urls.items()
        }
        for node, task in tasks.items():
            first_seen = node not in self._node_healthy
            try:
                ap_readings = await task
                readings.extend(ap_readings)
                if first_seen:
                    self._log.info("initial_node_state", node=node, healthy=True)
                elif not self._node_healthy[node]:
                    self._log.info("node_recovered", node=node)
                self._node_healthy[node] = True
            except Exception as exc:
                was_healthy = self._node_healthy.get(node, True)
                self._node_healthy[node] = False
                if first_seen:
                    self._log.info("initial_node_state", node=node, healthy=False)
                if was_healthy:
                    self._log.warning(
                        "node_unreachable",
                        node=node,
                        error=type(exc).__name__,
                    )

        return self._filter_tracked(readings)

    async def _scrape_ap(
        self,
        session: aiohttp.ClientSession,
        node: NodeName,
        url: str,
    ) -> list[StationReading]:
        """Scrape a single AP and parse its metrics.

        Uses ``response.text()`` which reads until EOF — a prior attempt
        with ``response.content.read(1<<20)`` truncated at the first TCP
        chunk (StreamReader.read(n) is single-chunk on aiohttp, not "read
        until n bytes or EOF"), silently dropping every wifi metric past
        byte ~2000 on real APs.  The 5s ``ClientTimeout`` in the session
        already bounds the scrape against a pathological exporter — no
        additional body cap is needed on a trusted LAN.
        """
        async with session.get(url) as response:
            response.raise_for_status()
            text = await response.text()
        return self._parse_metrics(text, node)

    @staticmethod
    def _parse_metrics(text: str, ap: NodeName) -> list[StationReading]:
        """Parse Prometheus text exposition format for wifi RSSI metrics.

        Lines that look like our metric (start with the prefix) but fail to
        parse raise ValueError. That bubbles up to the per-AP try/except in
        query() and the node gets marked unhealthy — the operator sees
        node_unreachable and investigates. Silent skipping of garbage from
        an AP hides real bugs.
        """
        ifname_ssid: dict[str, str] = {}
        stations: list[tuple[Mac, int, str | None]] = []
        for line in text.splitlines():
            if line.startswith(_NETWORK_PREFIX):
                n = _NETWORK_RE.match(line)
                if_n = _IFNAME_RE.search(n.group(1)) if n is not None else None
                ssid_n = _SSID_RE.search(n.group(1)) if n is not None else None
                if if_n is not None and ssid_n is not None:
                    ifname_ssid[if_n.group(1)] = ssid_n.group(1)
                continue
            if not line.startswith(_METRIC_PREFIX):
                continue
            m = _METRIC_RE.match(line)
            mac_m = _MAC_RE.search(m.group(1)) if m is not None else None
            if m is None or mac_m is None:
                raise ValueError(f"{ap}: malformed metric line: {line!r}")
            mac = Mac(mac_m.group(1).lower().replace("-", ":"))
            rssi = int(float(m.group(2)))
            if_m = _IFNAME_RE.search(m.group(1))
            stations.append((mac, rssi, if_m.group(1) if if_m else None))
        # The network line of an interface may come after its stations.
        return [
            StationReading(
                mac=mac,
                ap=ap,
                rssi=rssi,
                ssid=ifname_ssid.get(ifname) if ifname is not None else None,
            )
            for mac, rssi, ifname in stations
        ]

    def _filter_tracked(self, readings: list[StationReading]) -> list[StationReading]:
        """Keep only readings for tracked MACs or on a tracked SSID."""
        return [
            r
            for r in readings
            if r.mac in self._tracked_macs
            or (r.ssid is not None and r.ssid in self._tracked_ssids)
        ]

    @property
    def all_nodes_unhealthy(self) -> bool:
        """True iff every configured node failed its last scrape.

        Returns False before the first query (no evidence yet), and
        False when any node is currently healthy. Used by __main__._run
        as a circuit breaker: when this flips True, skip the engine
        cycle so a complete network outage can't manufacture false
        AWAY transitions (C3).
        """
        if not self._node_healthy:
            return False
        return not any(self._node_healthy.values())
