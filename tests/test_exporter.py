from prometheus_client import CollectorRegistry
from prometheus_client.exposition import generate_latest

from qwilt_cdn_exporter.exporter import Exporter, Settings, settled_interval
from qwilt_cdn_exporter.qc import QCError, parse

T = 1_800_000_000                      # an interval start (multiple of 300)
READY = T + 300 + 8 * 60            # when interval T is published with the default 8-minute settle
REPORT = {"startTime": T - 300, "intervalSize": 5, "intervalUnit": "min"}


def totals_report():
    return REPORT | {"data": [
        {"dimensions": {"siteName": "svc-a"}, "metrics": {
            "requests": [1, 300_000], "tps": [1, 1000.0], "hit-ratio": [1, 0.99], "cache-efficiency": [1, 0.98],
            "bandwidth": [1, 5e9], "cache-time-to-first-byte": [1, 2.0], "origin-time-to-first-byte": [1, 80.0]}},
        {"dimensions": {"siteName": "svc-b"}, "metrics": {"requests": [1, None]}}]}        # no data for T


def codes_report():
    return REPORT | {"data": [
        {"dimensions": {"siteName": "svc-a", "statusCode": "200"}, "metrics": {"requests": [1, 290_000]}},
        {"dimensions": {"siteName": "svc-a", "statusCode": "416"}, "metrics": {"requests": [1, 9_000]}},
        {"dimensions": {"siteName": "svc-a", "statusCode": "502"}, "metrics": {"requests": [1, 1_000]}}]}


class FakeAPI:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def interval(self, start, filters):
        self.calls.append((start, filters))
        if self.fail:
            raise QCError("QC API HTTP 500: Access is denied")
        return parse(totals_report(), codes_report(), start)


def scrape(exporter) -> str:
    registry = CollectorRegistry()
    registry.register(exporter)
    return generate_latest(registry).decode()


def settings(**kw):
    return Settings(api_key="k", cp="Some CP", **kw)


def test_parse_picks_the_requested_interval_and_skips_missing_values():
    data = parse(totals_report(), codes_report(), T)
    assert data["services"] == {"svc-a": {"requests": 300_000.0, "requests_per_second": 1000.0, "hit_ratio": 0.99,
                                          "cache_efficiency": 0.98, "bandwidth_bps": 5e9, "cache_ttfb_ms": 2.0,
                                          "origin_ttfb_ms": 80.0}}
    assert data["codes"][("svc-a", "416")] == 9000.0


def test_settled_interval_waits_for_late_data():
    # At T+10:00 the interval [T, T+5:00) ended 5 minutes ago: it's the newest settled one.
    assert settled_interval(T + 600, 5) == T
    assert settled_interval(T + 599, 5) == T - 300
    assert settled_interval(T + 900, 10) == T
    assert settled_interval(T + 300 + 8 * 60, 8) == T       # the default: 8 minutes after the interval ends


def test_metrics_are_served_with_units_and_labels():
    e = Exporter(settings(), FakeAPI(), clock=lambda: READY)
    assert e.refresh()
    out = scrape(e)
    assert 'qwilt_cdn_requests{delivery_service="svc-a"} 300000.0' in out
    assert 'qwilt_cdn_cache_ttfb_seconds{delivery_service="svc-a"} 0.002' in out
    assert 'qwilt_cdn_responses{delivery_service="svc-a",status_class="4xx",status_code="416"} 9000.0' in out
    assert "qwilt_cdn_interval_start_timestamp_seconds 1.8e+09" in out
    assert "qwilt_cdn_exporter_last_fetch_success 1.0" in out
    assert "svc-b" not in out                                  # no data for the interval: no series


def test_an_interval_is_fetched_once_however_often_it_is_scraped():
    api = FakeAPI()
    now = [READY]
    e = Exporter(settings(), api, clock=lambda: now[0])
    e.refresh(); e.refresh(); scrape(e)
    assert [c[0] for c in api.calls] == [T]
    now[0] += 300
    e.refresh()
    assert [c[0] for c in api.calls] == [T, T + 300]


def test_failures_show_in_health_metrics_and_old_data_expires():
    api = FakeAPI()
    now = [READY]
    e = Exporter(settings(max_age_minutes=30), api, clock=lambda: now[0])
    e.refresh()
    api.fail = True
    now[0] += 300
    assert not e.refresh()
    out = scrape(e)
    assert "qwilt_cdn_exporter_last_fetch_success 0.0" in out and "qwilt_cdn_exporter_fetch_errors_total 1.0" in out
    assert "qwilt_cdn_requests{" in out                        # still recent: the last good interval is kept
    now[0] = T + 300 + 31 * 60                                 # interval ended over 30 minutes ago
    out = scrape(e)
    assert "qwilt_cdn_requests{" not in out
    assert "qwilt_cdn_exporter_last_success_timestamp_seconds" in out


def test_filters_include_delivery_services_and_layers():
    s = settings(delivery_services=["svc-a", "svc-b"], traffic_layers=["egress", "midgress"])
    assert s.filters() == {"cps": "Some CP", "trafficLayers": "egress,midgress", "siteNames": "svc-a,svc-b"}


def test_without_a_cp_the_cps_filter_is_left_out():
    # The CP report then covers every CP the key may read, so the API key is all a customer must set.
    assert Settings(api_key="k").filters() == {"trafficLayers": "egress"}


def test_settings_require_only_the_key():
    import pytest
    with pytest.raises(SystemExit, match="QWILT_API_KEY"):
        Settings.from_env({})
    s = Settings.from_env({"QWILT_API_KEY": "k", "QWILT_DELIVERY_SERVICES": "a, b"})
    assert (s.cp, s.report, s.delivery_services, s.port) == ("", "cp", ["a", "b"], 9725)
    assert Settings.from_env({"QWILT_API_KEY": "k", "QWILT_CP": " c "}).cp == "c"
