"""Per-process counters and timings with bounded route templates, never resource IDs."""

import json
from collections import defaultdict

_requests = defaultdict(int)
_seconds = defaultdict(float)
_buckets = defaultdict(int)
BOUNDARIES = (0.01, 0.05, 0.1, 0.15, 0.3, 1, 3, 10, float("inf"))
_components = defaultdict(lambda: [0, 0.0, [0] * len(BOUNDARIES)])
_bytes = defaultdict(int)
_counts = defaultdict(int)


def observe_profile(route, profile, elapsed, response_bytes):
    for name, value in {"server": elapsed, **profile.seconds}.items():
        # Names are internal instrumentation constants, never client input.
        row = _components[route, name]
        row[0] += 1
        row[1] += value
        for index, boundary in enumerate(BOUNDARIES):
            row[2][index] += value <= boundary
    _bytes[route] += response_bytes
    for name, value in profile.counts.items():
        _counts[route, name] += value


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
    lines += [
        "# TYPE fairnest_request_component_seconds histogram",
        "# TYPE fairnest_response_bytes_total counter",
        "# TYPE fairnest_request_operations_total counter",
    ]
    for (route, component), (count, total, buckets) in sorted(_components.items()):
        labels = f"route={json.dumps(route)},component={json.dumps(component)}"
        lines += [
            f"fairnest_request_component_seconds_count{{{labels}}} {count}",
            f"fairnest_request_component_seconds_sum{{{labels}}} {total}",
        ]
        for boundary, bucket in zip(BOUNDARIES, buckets):
            le = "+Inf" if boundary == float("inf") else str(boundary)
            lines.append(
                f'fairnest_request_component_seconds_bucket{{{labels},le="{le}"}} {bucket}'
            )
    for route, total in sorted(_bytes.items()):
        lines.append(f"fairnest_response_bytes_total{{route={json.dumps(route)}}} {total}")
    for (route, operation), count in sorted(_counts.items()):
        lines.append(
            f"fairnest_request_operations_total{{route={json.dumps(route)},operation={json.dumps(operation)}}} {count}"
        )
    return "\n".join(lines) + "\n"
