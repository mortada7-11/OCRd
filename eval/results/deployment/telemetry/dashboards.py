"""Runs every query of the provisioned dashboards through Grafana, as ../telemetry-rtx-5090.md says.

    python dashboards.py [minutes]    the time range, 60 by default

Prints how many series or rows each panel gets, and exits with 1 if a query fails.
"""

import json
import sys
import urllib.error
import urllib.request

GRAFANA = "http://127.0.0.1:55331"
MINUTES = int(sys.argv[1]) if len(sys.argv) > 1 else 60


def call(path, body=None):
    request = urllib.request.Request(
        GRAFANA + path,
        data=json.dumps(body).encode() if body else None,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as error:
        return json.load(error)


def panels(items):
    for item in items:
        yield item
        yield from panels(item.get("panels", []))


failed = 0
for found in call("/api/search?type=dash-db"):
    dashboard = call(f"/api/dashboards/uid/{found['uid']}")["dashboard"]
    print(f"\n{dashboard['title']}")
    for panel in panels(dashboard["panels"]):
        if not panel.get("targets"):
            continue
        targets = json.loads(
            json.dumps(panel["targets"])
            .replace("$__range", f"{MINUTES * 60}s")
            .replace("$__rate_interval", "60s")
            .replace("$key_prefix", ".*")
        )
        for target in targets:
            target.setdefault("datasource", panel.get("datasource"))
            target.update(intervalMs=15000, maxDataPoints=1000)
        answer = call(
            "/api/ds/query", {"queries": targets, "from": f"now-{MINUTES}m", "to": "now"}
        )
        counts = []
        for target in targets:
            result = answer.get("results", {}).get(target["refId"], {"error": str(answer)[:200]})
            if "error" in result:
                failed += 1
                counts.append("ERROR " + result["error"])
                continue
            frames = [frame for frame in result.get("frames", []) if frame["data"]["values"]]
            if panel["type"] in ("logs", "table"):
                counts.append(f"{sum(len(frame['data']['values'][0]) for frame in frames)} rows")
            else:
                counts.append(f"{len(frames)} series")
        print(f"  {panel['title']}: {', '.join(counts)}")
sys.exit(failed > 0)
