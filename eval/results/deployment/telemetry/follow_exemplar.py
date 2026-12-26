"""Goes from an exemplar in Prometheus to its trace in Tempo and its log lines in Loki.

    python follow_exemplar.py [histogram]    ocrd_page_ocr_duration_seconds by default

It asks through Grafana's datasources, as a click on the exemplar does.
"""

import base64
import json
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter

DATASOURCES = "http://127.0.0.1:55331/api/datasources/proxy/uid"
HISTOGRAM = sys.argv[1] if len(sys.argv) > 1 else "ocrd_page_ocr_duration_seconds"


def get(datasource, path, **query):
    url = f"{DATASOURCES}/{datasource}{path}?{urllib.parse.urlencode(query)}"
    with urllib.request.urlopen(url, timeout=60) as reply:
        return json.load(reply)


now = time.time()
found = get(
    "prometheus", "/api/v1/query_exemplars", query=f"{HISTOGRAM}_bucket", start=now - 7200, end=now
)["data"]
exemplars = [(item["seriesLabels"], exemplar) for item in found for exemplar in item["exemplars"]]
if not exemplars:
    sys.exit(f"Prometheus has no exemplar of {HISTOGRAM}")
series, exemplar = max(exemplars, key=lambda pair: pair[1]["timestamp"])
trace_id = exemplar["labels"]["trace_id"]
print(f"{len(exemplars)} exemplars. The newest: {exemplar['value']} s at {series['instance']}")
print("trace_id", trace_id, "span_id", exemplar["labels"]["span_id"])

trace = get("tempo", f"/api/v2/traces/{trace_id}")["trace"]
spans = Counter()
marked = None
for resource in trace["resourceSpans"]:
    attributes = {item["key"]: item["value"] for item in resource["resource"]["attributes"]}
    service = attributes["service.name"]["stringValue"]
    for scope in resource["scopeSpans"]:
        for span in scope["spans"]:
            spans[service, span["name"]] += 1
            identifier = base64.b64decode(span["spanId"]).hex()
            if identifier == exemplar["labels"]["span_id"]:
                marked = f"{span['name']} of {service}"
print("the exemplar's span is", marked)
for (service, name), count in sorted(spans.items()):
    print(f"  {service}: {count} x {name}")

lines = get(
    "loki",
    "/loki/api/v1/query_range",
    query='{service_name=~"ocrd-.+"} | trace_id="%s"' % trace_id,
    start=int((now - 7200) * 1e9),
    limit=1000,
)["data"]["result"]
by_service = Counter()
for stream in lines:
    by_service[stream["stream"]["service_name"]] += len(stream["values"])
print("log lines:", dict(by_service))
