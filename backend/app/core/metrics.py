"""Process counters with bounded labels. Never label a metric with request data."""

from prometheus_client import CollectorRegistry, Counter, Histogram

registry = CollectorRegistry()
requests = Histogram(
    "opd_http_request_seconds",
    "API latency, including failed calls",
    ["endpoint", "status"],
    buckets=(0.05, 0.1, 0.5, 1, 2, 5, 10, 20, 45, 60),
    registry=registry,
)
inference = Counter(
    "opd_inference_total", "Interview reader outcomes", ["outcome"], registry=registry
)
