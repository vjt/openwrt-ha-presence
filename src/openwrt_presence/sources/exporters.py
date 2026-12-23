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

_SIGNAL_METRIC = "wifi_station_signal_dbm"
_AUTHORIZED_METRIC = "wifi_station_authorized"
_AUTHORIZED_TYPE_LINE = f"# TYPE {_AUTHORIZED_METRIC} gauge"
# Label order is not fixed: Lua tables iterate in any order.
_LABELS = (
    r'\{(?=[^}]*\bifname="(?P<ifname>[^"]+)")'
    r'(?=[^}]*\bmac="(?P<mac>[^"]+)")[^}]*\}'
)
_SIGNAL_RE = re.compile(
    rf"^{_SIGNAL_METRIC}{_LABELS}\s+(?P<value>-?\d+(?:\.\d+)?)\s*$",
)
_AUTHORIZED_RE = re.compile(
    rf"^{_AUTHORIZED_METRIC}{_LABELS}\s+(?P<value>[01])\s*$",
)


def _parse_station_line(
    pattern: re.Pattern[str], line: str, ap: NodeName
) -> tuple[str, Mac, str]:
    """Return (ifname, mac, value) of a metric line, or raise ValueError."""
    m = pattern.match(line)
    if m is None:
        raise ValueError(f"{ap}: malformed metric line: {line!r}")
    return m["ifname"], Mac(m["mac"].lower().replace("-", ":")), m["value"]


class ExporterSource:
    """Scrapes /metrics on each AP for the stations that are authorized.

    ``wifi_station_signal_dbm`` lists every *associated* station, and on a
    WPA network anybody can associate with any MAC and no credential.
    ``wifi_station_authorized`` says who finished authentication: only those
    are readings.
    """

    def __init__(
        self,
        node_urls: dict[NodeName, str],
        tracked_macs: AbstractSet[Mac],
        dns_cache_ttl: int = 300,
    ) -> None:
        self._node_urls = node_urls
        self._tracked_macs: frozenset[Mac] = frozenset(tracked_macs)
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
        """Parse the Prometheus text format into readings of authorized stations.

        A station counts only if hostapd reports it authorized on the same
        interface that reports its signal.

        Raises ValueError when a line of our metrics does not parse, and when
        the AP does not export ``wifi_station_authorized`` at all (collector
        missing or failed: the node is blind, not empty). That bubbles up to
        the per-AP try/except in query() and the node gets marked unhealthy —
        the operator sees node_unreachable and investigates. Silent skipping
        of garbage from an AP hides real bugs.
        """
        signals: list[tuple[str, Mac, int]] = []
        authorized: set[tuple[str, Mac]] = set()
        authorized_exported = False
        for line in text.splitlines():
            if line == _AUTHORIZED_TYPE_LINE:
                authorized_exported = True
            elif line.startswith(_SIGNAL_METRIC):
                ifname, mac, value = _parse_station_line(_SIGNAL_RE, line, ap)
                signals.append((ifname, mac, int(float(value))))
            elif line.startswith(_AUTHORIZED_METRIC):
                ifname, mac, value = _parse_station_line(_AUTHORIZED_RE, line, ap)
                if value == "1":
                    authorized.add((ifname, mac))
        if not authorized_exported:
            raise ValueError(
                f"{ap}: no {_AUTHORIZED_METRIC} metric: is the wifi_authorized "
                "collector (package wifi-dethrash-collector) installed?"
            )
        return [
            StationReading(mac=mac, ap=ap, rssi=rssi)
            for ifname, mac, rssi in signals
            if (ifname, mac) in authorized
        ]

    def _filter_tracked(self, readings: list[StationReading]) -> list[StationReading]:
        """Keep only readings for tracked MACs."""
        return [r for r in readings if r.mac in self._tracked_macs]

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
