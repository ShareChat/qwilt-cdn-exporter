"""Serves the latest complete 5-minute interval of Qwilt CDN delivery metrics on /metrics for Prometheus.

The QC API is polled once per interval in the background, however often Prometheus scrapes, so the scrape
interval doesn't change the load on the API. Configuration is by environment variable (see README).
"""

import argparse
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field

from prometheus_client import start_http_server
from prometheus_client.core import REGISTRY, CounterMetricFamily, GaugeMetricFamily
from prometheus_client.exposition import generate_latest
from prometheus_client.registry import Collector

from .qc import BUCKET, QCReports

log = logging.getLogger("qwilt_cdn_exporter")
PREFIX = "qwilt_cdn"

# Sample key -> (metric name, help, scale). Each is a gauge holding the value for one 5-minute interval.
GAUGES = {
    "requests": ("requests", "Requests in the interval (count per 5 minutes).", 1),
    "requests_per_second": ("requests_per_second", "Requests per second, averaged over the interval.", 1),
    "hit_ratio": ("hit_ratio", "Share of requests served from cache (0-1).", 1),
    "cache_efficiency": ("cache_efficiency", ("Share of bytes served from cache (0-1). Can be negative "
                                              "when content is compressed downstream but not upstream."), 1),
    "bandwidth_bps": ("bandwidth_bits_per_second", "Delivered bandwidth, averaged over the interval.", 1),
    "cache_ttfb_ms": ("cache_ttfb_seconds", ("Average time for the first byte to reach the client from the "
                                             "CDN cache, for requests served as cache hits."), 0.001),
    "origin_ttfb_ms": ("origin_ttfb_seconds", ("Average time for the first byte to reach the CDN cache from "
                                               "the origin, for requests served from the origin."), 0.001),
}


@dataclass
class Settings:
    api_key: str
    cp: str = ""                             # empty: every CP the API key may read
    report: str = "cp"
    delivery_services: list[str] = field(default_factory=list)
    traffic_layers: list[str] = field(default_factory=lambda: ["egress"])
    api_url: str = "https://delivery-reports.cqloud.com/api/3"
    settle_minutes: int = 8
    max_age_minutes: int = 30
    listen_address: str = "0.0.0.0"
    port: int = 9725

    @classmethod
    def from_env(cls, env=os.environ) -> "Settings":
        def items(name):
            return [x.strip() for x in env.get(name, "").split(",") if x.strip()]
        if not env.get("QWILT_API_KEY"):
            raise SystemExit("Set QWILT_API_KEY (see README).")
        return cls(api_key=env["QWILT_API_KEY"], cp=env.get("QWILT_CP", "").strip(),
                   report=env.get("QWILT_REPORT", "cp"),
                   delivery_services=items("QWILT_DELIVERY_SERVICES"),
                   traffic_layers=items("QWILT_TRAFFIC_LAYERS") or ["egress"],
                   api_url=env.get("QWILT_API_URL", cls.api_url),
                   settle_minutes=int(env.get("QWILT_SETTLE_MINUTES", 8)),
                   max_age_minutes=int(env.get("QWILT_MAX_AGE_MINUTES", 30)),
                   listen_address=env.get("QWILT_LISTEN_ADDRESS", "0.0.0.0"),
                   port=int(env.get("QWILT_PORT", 9725)))

    def filters(self) -> dict:
        # Without a cps filter the CP report covers every CP the key is allowed to read (per the API reference).
        f = {"trafficLayers": ",".join(self.traffic_layers)}
        if self.cp:
            f["cps"] = self.cp
        if self.delivery_services:
            f["siteNames"] = ",".join(self.delivery_services)
        return f


def settled_interval(now: float, settle_minutes: int) -> int:
    """Start of the newest interval that ended at least settle_minutes ago. Requests are counted once they
    complete, so an interval's data keeps arriving for several minutes after it ends; publishing too early
    would show drops that aren't real."""
    return int(now - settle_minutes * 60) // BUCKET * BUCKET - BUCKET


class Exporter(Collector):
    def __init__(self, settings: Settings, api, clock=time.time):
        self.settings, self.api, self.clock = settings, api, clock
        self.lock = threading.Lock()
        self.data: dict | None = None            # the latest interval
        self.interval: int | None = None         # its start time
        self.last_success: float | None = None
        self.last_duration = 0.0
        self.errors = 0
        self.last_ok = False

    def refresh(self) -> bool:
        """Fetch the newest settled interval if we don't have it yet. True when the data is current."""
        target = settled_interval(self.clock(), self.settings.settle_minutes)
        if self.interval is not None and self.interval >= target:
            return True
        started = time.monotonic()
        try:
            data = self.api.interval(target, self.settings.filters())
        except Exception as err:  # noqa: BLE001  (any failure is reported in the health metrics and retried)
            log.error("fetch of interval %s failed: %s", time.strftime("%H:%M", time.gmtime(target)), err)
            with self.lock:
                self.errors += 1
                self.last_ok = False
                self.last_duration = time.monotonic() - started
            return False
        with self.lock:
            self.data, self.interval = data, target
            self.last_success, self.last_ok = self.clock(), True
            self.last_duration = time.monotonic() - started
        log.info("interval %s: %d delivery services", time.strftime("%H:%M", time.gmtime(target)),
                 len(data["services"]))
        return True

    def run_forever(self):
        """Fetch each interval once it has settled; after a failure, retry every minute."""
        while True:
            ok = self.refresh()
            if ok:
                next_ready = settled_interval(self.clock(), self.settings.settle_minutes) + 2 * BUCKET \
                    + self.settings.settle_minutes * 60 + 15        # a little after the next interval settles
                delay = max(15.0, next_ready - self.clock())
            else:
                delay = 60.0
            time.sleep(delay)

    def collect(self):
        with self.lock:
            data, interval = self.data, self.interval
            last_success, last_ok, errors, duration = self.last_success, self.last_ok, self.errors, self.last_duration
        yield from self._health(interval, last_success, last_ok, errors, duration)
        # Don't serve old numbers as if they were current: after max_age_minutes without fresh data, the
        # delivery metrics disappear (so alerts on them go quiet) and the health metrics show why.
        if data is None or interval + BUCKET < self.clock() - self.settings.max_age_minutes * 60:
            return
        families = {key: GaugeMetricFamily(f"{PREFIX}_{name}", text, labels=["delivery_service"])
                    for key, (name, text, _) in GAUGES.items()}
        for service, values in sorted(data["services"].items()):
            for key, value in values.items():
                families[key].add_metric([service], value * GAUGES[key][2])
        yield from families.values()
        responses = GaugeMetricFamily(f"{PREFIX}_responses", "Responses in the interval by status code "
                                      "(count per 5 minutes).", labels=["delivery_service", "status_code",
                                                                        "status_class"])
        for (service, code), count in sorted(data["codes"].items()):
            responses.add_metric([service, code, f"{code[0]}xx"], count)
        yield responses

    def _health(self, interval, last_success, last_ok, errors, duration):
        g = GaugeMetricFamily(f"{PREFIX}_interval_start_timestamp_seconds",
                              "Start of the 5-minute interval the delivery metrics describe (Unix time).")
        if interval is not None:
            g.add_metric([], interval)
        yield g
        g = GaugeMetricFamily(f"{PREFIX}_exporter_last_success_timestamp_seconds",
                              "When the exporter last fetched data successfully (Unix time).")
        if last_success is not None:
            g.add_metric([], last_success)
        yield g
        yield GaugeMetricFamily(f"{PREFIX}_exporter_last_fetch_success",
                                "1 if the last fetch from the QC API succeeded, else 0.", value=int(last_ok))
        yield GaugeMetricFamily(f"{PREFIX}_exporter_last_fetch_duration_seconds",
                                "How long the last fetch took, including retries.", value=duration)
        yield CounterMetricFamily(f"{PREFIX}_exporter_fetch_errors", "Failed fetches from the QC API.", value=errors)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="fetch the latest interval, print the metrics and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings.from_env()
    exporter = Exporter(settings, QCReports(settings.api_key, settings.report, settings.api_url))
    if args.once:
        ok = exporter.refresh()
        REGISTRY.register(exporter)
        sys.stdout.write(generate_latest(REGISTRY).decode())
        return 0 if ok else 1
    REGISTRY.register(exporter)
    start_http_server(settings.port, addr=settings.listen_address)
    log.info("serving on %s:%d/metrics", settings.listen_address, settings.port)
    exporter.run_forever()


if __name__ == "__main__":
    sys.exit(main())
