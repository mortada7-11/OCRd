"""The assets in ``observability/`` keep up with the code: dashboards, alerts, examples and names.

A metric, log field, span or span attribute that is added, renamed or removed fails here until
``observability/telemetry.md`` and the dashboards follow. ``promtool`` checks the alerts and the
configuration of Prometheus where it is installed. Those of the Collector and Grafana are checked
with their tools by hand; ``observability/README.md`` says how.
"""

import ast
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from ocrd_v2.artifacts import ArtifactKind
from ocrd_v2.job_queue import Stage
from ocrd_v2.job_records import JobStatus
from ocrd_v2.telemetry import metrics
from ocrd_v2.telemetry.health import METRICS_PATH, Dependency
from ocrd_v2.telemetry.metrics import UNKNOWN_TOOL, CacheOutcome, GcKind, StageOutcome, ToolOutcome
from ocrd_v2.telemetry.names import Attribute, LogField, Span
from ocrd_v2.webhooks import AttemptError, DeliveryStatus

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "observability"
DASHBOARDS = {
    path.name: json.loads(path.read_text(encoding="utf-8"))
    for path in sorted((ASSETS / "grafana" / "dashboards").glob("*.json"))
}
DATASOURCES = {"prometheus": "prometheus", "tempo": "tempo", "loki": "loki"}
"""The UID of each datasource, and its type in Grafana."""


def asset(name: str) -> str:
    return (ASSETS / name).read_text(encoding="utf-8")


# --- the names in the code ------------------------------------------------------------


@dataclass(frozen=True)
class Metric:
    family: str
    kind: str
    labels: frozenset[str]

    @property
    def name(self) -> str:
        """As it is documented: what Prometheus stores, except for the parts of a histogram."""
        return self.family + {"counter": "_total", "info": "_info"}.get(self.kind, "")

    @property
    def series(self) -> dict[str, frozenset[str]]:
        """The series that a query can name, with their labels."""
        if self.kind != "histogram":
            return {self.name: self.labels}
        return {
            f"{self.family}_bucket": self.labels | {"le"},
            f"{self.family}_sum": self.labels,
            f"{self.family}_count": self.labels,
        }


KINDS = {
    "Counter": "counter",
    "Gauge": "gauge",
    "Histogram": "histogram",
    "Info": "info",
    "CounterMetricFamily": "counter",
    "GaugeMetricFamily": "gauge",
    "HistogramMetricFamily": "histogram",
    "InfoMetricFamily": "info",
}


def metrics_in_the_code() -> dict[str, Metric]:
    """Every metric that a module of the service creates, by its documented name.

    They are read from the source, because no process exposes all of them, and a metric without
    a value yet does not show its labels.
    """
    found = {}
    for path in (ROOT / "src" / "ocrd_v2").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and node.args):
                continue
            called = getattr(node.func, "attr", getattr(node.func, "id", None))
            family = getattr(node.args[0], "value", None)
            if called not in KINDS or not str(family).startswith("ocrd_"):
                continue
            named = {word.arg: word.value for word in node.keywords}
            labels = named.get("labels", named.get("labelnames"))
            if labels is None and len(node.args) > 2:
                labels = node.args[2]
            if KINDS[called] == "info":
                labels = labels or ast.Constant(("version",))
            values = () if labels is None else ast.literal_eval(labels)
            metric = Metric(str(family), KINDS[called], frozenset(values))
            found[metric.name] = metric
    return found


METRICS = metrics_in_the_code()

VLLM = frozenset({"model_name", "engine"})
GPU = frozenset({"gpu", "UUID", "Hostname", "modelName"})
EXTERNAL_SERIES = {
    "up": frozenset(),
    "process_resident_memory_bytes": frozenset(),
    # vLLM 0.19.0, vllm/v1/metrics/loggers.py
    "vllm:num_requests_running": VLLM,
    "vllm:num_requests_waiting": VLLM,
    "vllm:kv_cache_usage_perc": VLLM,
    "vllm:num_preemptions_total": VLLM,
    "vllm:prompt_tokens_total": VLLM,
    "vllm:generation_tokens_total": VLLM,
    "vllm:e2e_request_latency_seconds_bucket": VLLM | {"le"},
    "vllm:request_queue_time_seconds_bucket": VLLM | {"le"},
    # NVIDIA dcgm-exporter 4.10.0, etc/default-counters.csv
    "DCGM_FI_DEV_GPU_UTIL_RATIO": GPU,
    "DCGM_FI_DEV_FB_USED_BYTES": GPU,
    "DCGM_FI_DEV_FB_CAPACITY_BYTES": GPU,
    "DCGM_FI_DEV_GPU_TEMP_CELSIUS": GPU,
    "DCGM_FI_DEV_BOARD_POWER_WATTS": GPU,
}
"""What the dashboards show of other software, with the versions its names were read from."""
SERIES = EXTERNAL_SERIES | {
    name: labels for metric in METRICS.values() for name, labels in metric.series.items()
}
TARGET_LABELS = {"job", "instance"}
"""Added by Prometheus to everything it scrapes."""


def services_in_the_code() -> set[str]:
    """The names under which the processes report, which ``cli.py`` gives them."""
    names = re.findall(r'"(ocrd-[a-z]+)"', (ROOT / "src/ocrd_v2/cli.py").read_text("utf-8"))
    return set(names)


def test_every_exposed_metric_is_found_in_the_source():
    """Otherwise the other tests would not notice a metric that is made in some new way."""
    exposed = re.findall(r"^# TYPE (ocrd_\w+) (\w+)$", metrics.exposition().decode(), re.MULTILINE)

    assert exposed
    assert set(exposed) <= {(metric.family, metric.kind) for metric in METRICS.values()}


# --- documentation --------------------------------------------------------------------


def documented(heading: str) -> list[list[str]]:
    """The rows of the table below ``heading`` in the documentation of the names."""
    section = asset("telemetry.md").split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    rows = [line.strip("|").split("|") for line in section.splitlines() if line.startswith("| `")]
    return [[cell.strip() for cell in row] for row in rows]


def code(cell: str) -> set[str]:
    return set(re.findall(r"`([^`]+)`", cell))


def test_every_metric_is_documented_with_its_type_and_labels():
    rows = {name.strip("`"): (kind, code(labels)) for name, kind, labels, _ in documented("Metrics")}

    assert rows == {name: (metric.kind, set(metric.labels)) for name, metric in METRICS.items()}


@pytest.mark.parametrize(
    ("heading", "names"),
    [("Log fields", LogField), ("Spans", Span), ("Span attributes", Attribute)],
)
def test_every_log_field_span_and_attribute_is_documented(heading, names):
    rows = [row[0].strip("`") for row in documented(heading)]

    assert len(rows) == len(set(rows))
    assert set(rows) - {"{method} {route}"} == {name.value for name in names}


def test_every_service_is_documented():
    (row,) = [row for row in documented("Log fields") if row[0] == "`service`"]

    assert code(row[1]) == services_in_the_code()


FIXED_VALUES = {
    ("ocrd_queue_depth", "stage"): Stage,
    ("ocrd_queue_wait_seconds", "stage"): Stage,
    ("ocrd_stage_duration_seconds", "stage"): Stage,
    ("ocrd_stages_running", "stage"): Stage,
    ("ocrd_job_failures_total", "stage"): Stage,
    ("ocrd_stage_duration_seconds", "outcome"): StageOutcome,
    ("ocrd_result_cache_total", "outcome"): CacheOutcome,
    ("ocrd_mcp_tool_call_duration_seconds", "outcome"): ToolOutcome,
    ("ocrd_mcp_tool_call_duration_seconds", "tool"): {
        "submit_document", "create_upload", "get_job", "read_artifact", "get_download_url",
        "delete_job", UNKNOWN_TOOL,
    },
    ("ocrd_export_duration_seconds", "output"): ArtifactKind,
    ("ocrd_output_failures_total", "output"): ArtifactKind,
    ("ocrd_gc_deleted_total", "kind"): GcKind,
    ("ocrd_gc_failures_total", "kind"): GcKind,
    ("ocrd_dependency_up", "dependency"): Dependency,
    ("ocrd_webhook_attempts_total", "outcome"): {*AttemptError, "delivered"},
    ("ocrd_webhook_deliveries_total", "status"): set(DeliveryStatus) - {DeliveryStatus.PENDING},
    ("ocrd_jobs_finished_total", "status"): (
        set(JobStatus) - {JobStatus.QUEUED, JobStatus.RUNNING} | {"deleted", "expired"}
    ),
}


def test_the_values_of_every_label_are_documented():
    """Every label needs a row that says what bounds it, and those of an enum list its values."""
    rows = {
        (metric, label.strip("`")): code(values)
        for label, on, values in documented("Label values")
        for metric in code(on)
    }

    assert set(rows) == {(name, label) for name, metric in METRICS.items() for label in metric.labels}
    assert {key: rows[key] for key in FIXED_VALUES} == {
        key: {str(value) for value in values} for key, values in FIXED_VALUES.items()
    }


# --- queries --------------------------------------------------------------------------

STRINGS = re.compile(r'"(?:[^"\\]|\\.)*"|`[^`]*`')
GROUPING = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\(([^)]*)\)")


def words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text))


def check_promql(query: str) -> set[str]:
    """The series that ``query`` names, all of which must exist and have the labels it uses."""
    bare = STRINGS.sub('""', query)
    used = set()
    for name, matchers in re.findall(
        r"(?<![\w:])((?:ocrd_|vllm:|DCGM_|process_)[\w:]*|up\b)(?:\{([^}]*)\})?", bare
    ):
        assert name in SERIES, f"no metric is called {name}: {query}"
        filtered = set(re.findall(r"(\w+)\s*(?:=~|!~|!=|=)", matchers))
        assert filtered <= SERIES[name] | TARGET_LABELS, query
        used.add(name)
    assert used, f"no known metric: {query}"
    grouped = set().union(*(words(labels) for labels in GROUPING.findall(bare)))
    assert grouped <= TARGET_LABELS.union(*(SERIES[name] for name in used)), query
    return used


LOKI_LABELS = {"service_name", "severity_text"}
"""What Loki makes of the service and the level of a line that arrives over OTLP."""


def check_logql(query: str) -> None:
    bare = STRINGS.sub('""', query)
    grouped = set().union(*(words(labels) for labels in GROUPING.findall(bare)))
    filtered = set(re.findall(r"(\w+)\s*(?:=~|!~|!=|=)", bare))
    assert "service_name" in filtered, query
    assert grouped | filtered <= {field.value for field in LogField} | LOKI_LABELS, query


def check_traceql(query: str) -> None:
    spans = set(re.findall(r'(?<![\w.])name\s*=\s*"([^"]*)"', query))
    assert spans <= {span.value for span in Span}, query
    bare = STRINGS.sub('""', query)
    assert set(re.findall(r"\bspan\.([\w.]+)", bare)) <= {name.value for name in Attribute}, query
    assert set(re.findall(r"\bresource\.([\w.]+)", bare)) <= {"service.name"}, query


# --- dashboards -----------------------------------------------------------------------


def panels(dashboard: dict) -> list[dict]:
    """Every panel, including those inside collapsed rows."""
    return [
        inner for panel in dashboard["panels"] for inner in [panel, *panel.get("panels", [])]
    ]


def targets(dashboard: dict) -> list[dict]:
    return [target for panel in panels(dashboard) for target in panel.get("targets", [])]


def test_the_dashboards_are_overview_workers_and_keys():
    assert {name: dashboard["uid"] for name, dashboard in DASHBOARDS.items()} == {
        "overview.json": "ocrd-overview",
        "workers-gpu.json": "ocrd-workers-gpu",
        "api-keys-limits.json": "ocrd-api-keys-limits",
    }


@pytest.mark.parametrize("name", DASHBOARDS)
def test_a_dashboard_has_the_fields_that_grafana_needs(name):
    dashboard = DASHBOARDS[name]

    assert dashboard["id"] is None, "Grafana assigns the ID"
    assert dashboard["title"].startswith("OCRd") and "ocrd" in dashboard["tags"]
    assert isinstance(dashboard["schemaVersion"], int)
    assert {"from", "to"} <= set(dashboard["time"])
    assert not {"__inputs", "__requires"} & set(dashboard), "exported for sharing, not provisioning"
    ids = [panel["id"] for panel in panels(dashboard)]
    assert len(ids) == len(set(ids))
    for panel in panels(dashboard):
        assert panel["title"] and panel["type"]
        if panel["type"] in ("row", "text"):
            continue
        assert panel["description"], panel["title"]
        assert panel["targets"], panel["title"]
        refs = [target["refId"] for target in panel["targets"]]
        assert len(refs) == len(set(refs)), panel["title"]


@pytest.mark.parametrize("name", DASHBOARDS)
def test_the_panels_of_a_dashboard_do_not_overlap(name):
    taken: dict[tuple[int, int], str] = {}
    for panel in DASHBOARDS[name]["panels"]:
        x, y, width, height = (panel["gridPos"][side] for side in "xywh")
        assert x >= 0 and width > 0 and x + width <= 24, panel["title"]
        for cell in ((column, row) for column in range(x, x + width) for row in range(y, y + height)):
            assert cell not in taken, f"{panel['title']} covers {taken[cell]}"
            taken[cell] = panel["title"]


@pytest.mark.parametrize("name", DASHBOARDS)
def test_a_dashboard_uses_only_the_stable_datasource_uids(name):
    def references(value) -> list[dict]:
        if isinstance(value, list):
            return [found for item in value for found in references(item)]
        if not isinstance(value, dict):
            return []
        own = [value["datasource"]] if "datasource" in value else []
        return own + [found for item in value.values() for found in references(item)]

    found = references(DASHBOARDS[name])

    assert found
    builtin = {"type": "grafana", "uid": "-- Grafana --"}
    for reference in found:
        assert reference == builtin or DATASOURCES.get(reference["uid"]) == reference["type"]
    for panel in panels(DASHBOARDS[name]):
        for target in panel.get("targets", []):
            assert target["datasource"] == panel["datasource"], panel["title"]


@pytest.mark.parametrize("name", DASHBOARDS)
def test_the_queries_of_a_dashboard_use_names_that_exist(name):
    for target in targets(DASHBOARDS[name]):
        match target["datasource"]["type"]:
            case "prometheus":
                used = check_promql(target["expr"])
                shown = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", target.get("legendFormat", "")))
                assert shown <= TARGET_LABELS.union(*(SERIES[series] for series in used))
            case "loki":
                check_logql(target["expr"])
            case "tempo":
                check_traceql(target["query"])


def test_every_metric_is_on_a_dashboard():
    shown = set().union(
        *(
            check_promql(target["expr"])
            for dashboard in DASHBOARDS.values()
            for target in targets(dashboard)
            if target["datasource"]["type"] == "prometheus"
        )
    )

    missing = {name for name, metric in METRICS.items() if not shown & set(metric.series)}
    assert missing == set(), "add these metrics to a dashboard in observability/grafana/dashboards/"


# --- alerts and example configurations ------------------------------------------------


def alert_expressions() -> list[str]:
    alerts = asset("prometheus/ocrd-alerts.yml")
    return re.findall(r"^ +expr: \|\n((?: {10}.*\n)+)", alerts, re.MULTILINE)


def test_queries_about_requests_tell_the_services_apart():
    """The services that answer requests count them in the same metrics; only the scrape job differs."""
    queries = alert_expressions() + [
        target["expr"]
        for dashboard in DASHBOARDS.values()
        for target in targets(dashboard)
        if target["datasource"]["type"] == "prometheus"
    ]

    about_requests = [query for query in queries if "ocrd_http_" in query]
    assert about_requests
    for query in about_requests:
        by_job = any("job" in words(labels) for labels in GROUPING.findall(query))
        selectors = re.findall(r"ocrd_http_\w+(?:\{([^}]*)\})?", query)
        assert by_job or all(re.search(r"\bjob=", matchers) for matchers in selectors), query


def test_the_alerts_use_metrics_that_exist():
    alerts, expressions = asset("prometheus/ocrd-alerts.yml"), alert_expressions()

    assert len(expressions) == alerts.count("- alert:") == alerts.count("expr:")
    used = set().union(*(check_promql(expression) for expression in expressions))
    # Without these two, documents can stay longer than allowed and nobody knows (ADR 0005).
    assert {"ocrd_gc_failures_total", "ocrd_gc_last_success_timestamp_seconds"} <= used


def run_promtool(directory: Path, *arguments: str) -> None:
    command = shutil.which("promtool")
    if command is None:
        pytest.skip("needs promtool")
    done = subprocess.run(
        [command, *arguments], cwd=directory, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_alerts_fire_when_they_should():
    run_promtool(ASSETS / "prometheus", "test", "rules", "ocrd-alerts.test.yml")


def test_prometheus_accepts_its_configuration():
    run_promtool(ASSETS / "prometheus", "check", "config", "prometheus.yml")


def test_a_service_without_requests_has_no_share_of_failed_ones(tmp_path):
    """Its share is not a number, which the panel would show as NaN."""
    (panel,) = [
        panel for panel in panels(DASHBOARDS["overview.json"]) if panel["title"] == "Requests failed"
    ]
    (target,) = panel["targets"]
    counted = 'ocrd_http_requests_total{job="%s", route="/", status="%s"}'
    series = {
        counted % ("ocrd-api", "200"): "0+3x60",
        counted % ("ocrd-api", "503"): "0+1x60",
        counted % ("ocrd-web", "200"): "0+1x60",
        counted % ("ocrd-idle", "200"): "7x60",
    }
    test = {
        "interval": "1m",
        "input_series": [{"series": name, "values": values} for name, values in series.items()],
        "promql_expr_test": [
            {
                "expr": target["expr"].replace("$__range", "30m"),
                "eval_time": "1h",
                "exp_samples": [
                    {"labels": '{job="ocrd-api"}', "value": 0.25},
                    {"labels": '{job="ocrd-web"}', "value": 0},
                ],
            }
        ],
    }
    # YAML includes JSON.
    (tmp_path / "panel.yml").write_text(json.dumps({"tests": [test]}), encoding="utf-8")

    run_promtool(tmp_path, "test", "rules", "panel.yml")


def test_the_datasources_have_the_stable_uids():
    provisioning = asset("grafana/provisioning/datasources/ocrd.yaml")

    found = re.findall(r"^    type: (\w+)\n    uid: (\w+)$", provisioning, re.MULTILINE)
    assert {uid: kind for kind, uid in found} == DATASOURCES
    linked = set(re.findall(r"datasourceUid: (\S+)", provisioning))
    assert linked <= set(DATASOURCES)


def test_prometheus_scrapes_every_process_where_it_serves_metrics():
    config = asset("prometheus/prometheus.yml")

    jobs = {
        name: (path, re.findall(r'(?:"[^":\s]+:|\bport: )(\d+)', rest))
        for name, path, rest in re.findall(
            r"- job_name: (\S+)\n +metrics_path: (\S+)\n((?:(?! +- job_name).*\n)+)", config
        )
    }
    assert services_in_the_code() <= set(jobs), "scrape the new service too"
    assert jobs == {
        "ocrd-api": (METRICS_PATH, ["8000"]),
        "ocrd-worker": (METRICS_PATH, ["8001"]),
        "ocrd-web": (METRICS_PATH, ["8080"]),
        "ocrd-mcp": (METRICS_PATH, ["8090"]),
        "ocrd-vllm": ("/metrics", ["8000"]),
        "ocrd-gpu": ("/metrics", ["9400"]),
    }


def test_the_collector_takes_both_otlp_protocols_and_both_signals():
    config = asset("otel-collector/config.yaml")

    assert re.search(r"grpc:\n +endpoint: 0\.0\.0\.0:4317\n", config)
    assert re.search(r"http:\n +endpoint: 0\.0\.0\.0:4318\n", config)
    pipelines = re.findall(r"^    (\w+):\n      receivers: \[otlp\]", config, re.MULTILINE)
    assert pipelines == ["traces", "logs"]
