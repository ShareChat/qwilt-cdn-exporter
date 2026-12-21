"""Reads one 5-minute interval of delivery metrics from the Qwilt QC Delivery Reports API (read-only)."""

import logging
import random
import time

import requests

BUCKET = 300                      # the API's finest granularity: 5-minute intervals
log = logging.getLogger(__name__)

# API metric name -> our sample key. TTFB comes in milliseconds and is converted to seconds when exported.
TOTALS = {
    "requests": "requests",
    "tps": "requests_per_second",
    "hit-ratio": "hit_ratio",
    "cache-efficiency": "cache_efficiency",
    "bandwidth": "bandwidth_bps",
    "cache-time-to-first-byte": "cache_ttfb_ms",
    "origin-time-to-first-byte": "origin_ttfb_ms",
}


class QCError(RuntimeError):
    pass


class QCReports:
    def __init__(self, api_key: str, report: str = "cp", base_url: str = "https://delivery-reports.cqloud.com/api/3",
                 retries: int = 3, timeout: float = 30.0):
        self.url = f"{base_url.rstrip('/')}/reports/{report}/aggregation"
        self.retries, self.timeout = retries, timeout
        self.session = requests.Session()
        self.session.headers["X-API-Key"] = api_key

    def report(self, params: dict) -> dict:
        """One report request. Temporary failures (timeouts, connection errors, 429, 5xx) are retried with
        exponential backoff; permanent ones (other 4xx, "Access is denied") fail at once."""
        attempts = 1 + self.retries
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                r = self.session.get(self.url, params=params, timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as err:
                if last:
                    raise QCError(f"QC API unreachable after {attempts} attempts: {err}") from None
                self._backoff(attempt, None, type(err).__name__)
                continue
            if r.ok:
                return r.json()
            message = r.json().get("message", "") if "json" in r.headers.get("content-type", "") else r.text[:200]
            error = f"QC API HTTP {r.status_code}: {message}"
            # QC answers permission problems with 500 "Access is denied"; retrying can't fix those.
            permanent = "denied" in message.lower() or "bad_request" in message.lower()
            temporary = (r.status_code == 429 or r.status_code >= 500) and not permanent
            if not temporary or last:
                raise QCError(error)
            self._backoff(attempt, r.headers.get("Retry-After"), error)
        raise AssertionError("unreachable")

    @staticmethod
    def _backoff(attempt: int, retry_after: str | None, reason: str):
        delay = 2 ** attempt * (1 + random.random() / 2)          # 1s, 2s, 4s… plus jitter
        if retry_after and retry_after.isdigit():
            delay = max(delay, min(float(retry_after), 30.0))
        log.warning("%s; retrying in %.1fs", reason, delay)
        time.sleep(delay)

    def interval(self, start: int, filters: dict) -> dict:
        """Metrics for the 5-minute interval starting at `start`, per delivery service:
        {"services": {name: {key: value}}, "codes": {(name, status_code): requests}}."""
        params = {"from": start, "to": start + BUCKET, "intervalUnit": "min", "intervalSize": BUCKET // 60} | filters
        totals = self.report(params | {"metrics": ",".join(TOTALS), "groupBy": "time,siteName"})
        codes = self.report(params | {"metrics": "requests", "groupBy": "time,siteName,statusCode"})
        return parse(totals, codes, start)


def value_at(report: dict, values: list, start: int):
    """The value for the interval starting at `start`, or None if the report doesn't cover it."""
    step = report["intervalSize"] * {"min": 60, "minute": 60, "hr": 3600, "hour": 3600}[report["intervalUnit"]]
    i, rest = divmod(start - report["startTime"], step)
    return values[i] if rest == 0 and 0 <= i < len(values) else None


def parse(totals: dict, codes: dict, start: int) -> dict:
    services: dict[str, dict[str, float]] = {}
    for group in totals.get("data", []):
        name = (group.get("dimensions") or {}).get("siteName", "")
        for api_name, key in TOTALS.items():
            v = value_at(totals, group["metrics"].get(api_name, []), start)
            if v is not None:
                services.setdefault(name, {})[key] = float(v)

    by_code: dict[tuple[str, str], float] = {}
    for group in codes.get("data", []):
        dims = group.get("dimensions") or {}
        v = value_at(codes, group["metrics"].get("requests", []), start)
        if v is not None and dims.get("statusCode"):
            by_code[(dims.get("siteName", ""), str(dims["statusCode"]))] = float(v)
    return {"services": services, "codes": by_code}
