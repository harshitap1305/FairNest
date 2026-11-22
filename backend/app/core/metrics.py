"""Small per-process Prometheus counters; no student IDs or URL labels."""

from collections import defaultdict

_requests = defaultdict(int)
_seconds = defaultdict(float)
_buckets = defaultdict(int)
BOUNDARIES = (0.01, 0.05, 0.1, 0.3, 1, 3, 10, float("inf"))


def observe(method, status, seconds):
    key = (method, str(status))
    _requests[key] += 1
    _seconds[key] += seconds
    for boundary in BOUNDARIES:
        if seconds <= boundary:
            _buckets[(*key, boundary)] += 1


def render():
    lines = [
        "# HELP fairnest_http_requests_total Completed HTTP requests.",
        "# TYPE fairnest_http_requests_total counter",
        "# HELP fairnest_http_request_duration_seconds Request wall time in seconds.",
        "# TYPE fairnest_http_request_duration_seconds histogram",
    ]
    for (method, status), count in sorted(_requests.items()):
        labels = f'method="{method}",status="{status}"'
        lines += [
            f"fairnest_http_requests_total{{{labels}}} {count}",
            f"fairnest_http_request_duration_seconds_count{{{labels}}} {count}",
            f"fairnest_http_request_duration_seconds_sum{{{labels}}} {_seconds[method, status]}",
        ]
        for boundary in BOUNDARIES:
            le = "+Inf" if boundary == float("inf") else str(boundary)
            lines.append(
                f'fairnest_http_request_duration_seconds_bucket{{{labels},le="{le}"}} {_buckets[method, status, boundary]}'
            )
    return "\n".join(lines) + "\n"
