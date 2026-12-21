# qwilt-cdn-exporter

A Prometheus exporter for your Qwilt CDN delivery metrics. It reads the [QC Delivery Reports CP Aggregation Metrics API](https://api-docs.qwilt.cqloud.com/docs/Observability/Delivery%20Reports%20CP%20Aggregation%20Metrics%20API/delivery-reports-cp-api-start-here/) with your own API key and serves the latest complete 5-minute interval on `/metrics`, per delivery service.

The exporter calls the QC API once per 5-minute interval (two report requests), however often Prometheus scrapes it.

## Before you start

You need a QC API key that can read Delivery Reports for your content. A viewer (read-only) key is enough. See [Authentication](https://api-docs.qwilt.cqloud.com/docs/Authentication/authentication/) in the Qwilt API documentation for how to create one.

## Quick start

```bash
docker build -t qwilt-cdn-exporter .
docker run -d -p 9725:9725 -e QWILT_API_KEY qwilt-cdn-exporter
curl -s localhost:9725/metrics | grep '^qwilt_cdn_'
```

Without Docker (Python 3.12+ and [uv](https://docs.astral.sh/uv/)):
```bash
uv sync
QWILT_API_KEY=… uv run qwilt-cdn-exporter --once   # fetch once, print, exit
QWILT_API_KEY=… uv run qwilt-cdn-exporter          # serve /metrics
```

Prometheus scrape config:
```yaml
scrape_configs:
  - job_name: qwilt-cdn
    scrape_interval: 60s
    static_configs:
      - targets: ["qwilt-cdn-exporter:9725"]
```
A 60-second scrape interval is plenty: the values change once every 5 minutes. Scraping more often doesn't add API load, but it doesn't add information either.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `QWILT_API_KEY` | *(required)* | QC API key with read access to Delivery Reports. Keep it in a secret, not in files. |
| `QWILT_CP` | all your CPs | Limit the report to these content providers (comma-separated, names exactly as in QC). By default the report covers every CP your API key can read. |
| `QWILT_DELIVERY_SERVICES` | all | Comma-separated delivery services (site names) to include. |
| `QWILT_TRAFFIC_LAYERS` | `egress` | Comma-separated traffic layers, see [Traffic Layers](https://api-docs.qwilt.cqloud.com/docs/Observability/Delivery%20Reports%20CP%20Aggregation%20Metrics%20API/delivery-reports-cp-aggregation-api-additional-api-details/#traffic-layers). `egress` is traffic delivered to clients. |
| `QWILT_SETTLE_MINUTES` | `8` | How long after an interval ends before it's published. See [Timing](#timing). |
| `QWILT_MAX_AGE_MINUTES` | `30` | Stop serving delivery metrics when the newest data is older than this, so stale values can't look current. |
| `QWILT_PORT` / `QWILT_LISTEN_ADDRESS` | `9725` / `0.0.0.0` | Where `/metrics` is served. |
| `QWILT_API_URL` | `https://delivery-reports.cqloud.com/api/3` | |

## Metrics

All delivery metrics are **gauges** labelled `delivery_service`, holding the value for **one 5-minute interval**: the newest complete one. How Qwilt calculates each metric is described in [Observability Metrics](https://docs.qwilt.com/en/under-the-hood/observability-metrics).

| Metric | Unit | Meaning |
|---|---|---|
| `qwilt_cdn_requests` | count per 5 min | All requests in the interval. Use it as the denominator for error %. |
| `qwilt_cdn_requests_per_second` | requests/s | The same, averaged over the interval (`requests / 300`). |
| `qwilt_cdn_responses{status_code, status_class}` | count per 5 min | Responses by status code, e.g. `status_code="502"`, `status_class="5xx"`. Every code that occurred is listed. A code with no responses in the interval has no series. |
| `qwilt_cdn_hit_ratio` | 0–1 | Request hit ratio: share of requests served from cache. |
| `qwilt_cdn_cache_efficiency` | 0–1 | Volume hit ratio: share of bytes served from cache. Can be low or negative when content is compressed downstream but not upstream. |
| `qwilt_cdn_bandwidth_bits_per_second` | bits/s | Delivered bandwidth, averaged over the interval. |
| `qwilt_cdn_cache_ttfb_seconds` | seconds | Average time for the first byte to reach the client from the CDN cache, for requests served as cache hits. |
| `qwilt_cdn_origin_ttfb_seconds` | seconds | Average time for the first byte to reach the CDN cache from your origin, for requests served from the origin. `0` when there were none. |

Exporter health (no labels):

| Metric | Meaning |
|---|---|
| `qwilt_cdn_interval_start_timestamp_seconds` | Start of the interval the delivery metrics describe (Unix time). |
| `qwilt_cdn_exporter_last_success_timestamp_seconds` | Last successful fetch from the QC API. |
| `qwilt_cdn_exporter_last_fetch_success` | `1` if the last fetch succeeded, `0` if it failed. |
| `qwilt_cdn_exporter_last_fetch_duration_seconds` | Duration of the last fetch, including retries. |
| `qwilt_cdn_exporter_fetch_errors_total` | Failed fetches since start. |

Standard `process_*` and `python_*` metrics are included too.

### Example alert rules

```yaml
groups:
  - name: qwilt-cdn
    rules:
      - alert: QwiltCdn5xxRateHigh               # 5xx above 10 per second
        expr: sum by (delivery_service) (qwilt_cdn_responses{status_class="5xx"}) / 300 > 10
        for: 10m
      - alert: QwiltCdn4xxRateHigh               # 4xx above 3%, leaving out 416 and 499 (client behaviour)
        expr: |
          sum by (delivery_service) (qwilt_cdn_responses{status_class="4xx", status_code!~"416|499"})
            / sum by (delivery_service) (qwilt_cdn_requests) > 0.03
          and sum by (delivery_service) (qwilt_cdn_requests) > 1000
        for: 10m
      - alert: QwiltCdnHitRatioLow
        expr: qwilt_cdn_hit_ratio < 0.98 and qwilt_cdn_requests > 1000
        for: 10m
      - alert: QwiltCdnBandwidthChange           # 1-hour average vs the same hour a day earlier
        expr: |
          abs(avg_over_time(qwilt_cdn_bandwidth_bits_per_second[1h])
              / avg_over_time(qwilt_cdn_bandwidth_bits_per_second[1h] offset 1d) - 1) > 0.10
        for: 10m
      - alert: QwiltCdnExporterStale             # no fresh data: exporter down, API key or API problem
        expr: time() - qwilt_cdn_exporter_last_success_timestamp_seconds > 900 or absent(qwilt_cdn_exporter_last_success_timestamp_seconds)
        for: 5m
```
`for: 10m` means two consecutive intervals. The values are counts per interval, so use them directly, not with `rate()`. The thresholds are examples: set them for your own traffic.

## Timing

- **Granularity:** 5 minutes. That's the finest the QC Delivery Reports API provides. 1-minute data isn't available.
- **Delay:** requests are counted once they complete, so data for an interval keeps arriving for several minutes after it ends. The exporter publishes an interval `QWILT_SETTLE_MINUTES` after it ends, so a value is typically 8 to 13 minutes behind real time. A shorter setting shows values sooner, but they may be incomplete.
- **Timestamps:** Prometheus stamps each sample with the scrape time. The interval a value describes is in `qwilt_cdn_interval_start_timestamp_seconds`. Graphs are therefore shifted by that delay.
- **Revisions:** each interval is published once and isn't revised. A small amount of data that arrives after that isn't reflected.

## Troubleshooting

- `qwilt_cdn_exporter_last_fetch_success 0` and an HTTP 401 error in the logs: the API key is wrong or has expired.
- `qwilt_cdn_exporter_last_fetch_success 0` and an "Access is denied" error in the logs: the API key can't read Delivery Reports for this content. Contact Qwilt.
- No `qwilt_cdn_requests` series, but the fetch succeeded: check `QWILT_CP` and `QWILT_DELIVERY_SERVICES` (exact spelling, case-sensitive), or leave them unset.
- Temporary API errors (timeouts, 429, 5xx) are retried 3 times with backoff, then retried every minute.

## Support

This exporter is provided as-is, without a support commitment or SLA. Questions can go to your Qwilt account team on a best-effort basis.

## License

MIT. See [LICENSE](LICENSE).
