import pytest
from datetime import datetime, timezone
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_watch import HealthRegistry
from fastapi_watch._dashboard import render_dashboard
from fastapi_watch.models import HealthReport, ProbeResult, ProbeStatus
from fastapi_watch.probes import NoOpProbe


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_report(
    probes: list[ProbeResult] | None = None,
    status: ProbeStatus = ProbeStatus.HEALTHY,
) -> HealthReport:
    if probes is None:
        probes = [ProbeResult(name="mem", status=ProbeStatus.HEALTHY)]
    return HealthReport.from_results(
        probes,
        checked_at=datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc),
        timezone="UTC",
    )


# ---------------------------------------------------------------------------
# render_dashboard — structure
# ---------------------------------------------------------------------------

def test_render_returns_html_document():
    html = render_dashboard(_make_report(), stream_url="/health/status/stream")
    assert html.strip().startswith("<!DOCTYPE html>")
    assert "</html>" in html


def test_render_includes_probe_name():
    report = _make_report([ProbeResult(name="postgres", status=ProbeStatus.HEALTHY)])
    html = render_dashboard(report, stream_url="/health/status/stream")
    assert "postgres" in html


def test_render_includes_all_probe_names():
    probes = [
        ProbeResult(name="db", status=ProbeStatus.HEALTHY),
        ProbeResult(name="cache", status=ProbeStatus.UNHEALTHY, error="timeout"),
    ]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "db" in html
    assert "cache" in html


# ---------------------------------------------------------------------------
# render_dashboard — overall status
# ---------------------------------------------------------------------------

def test_render_healthy_report_states_all_probes_healthy():
    report = _make_report([ProbeResult(name="db", status=ProbeStatus.HEALTHY)])
    html = render_dashboard(report, stream_url="/health/status/stream")
    assert '<h1 class="status-badge" id="status-badge-text">All 1 probe healthy</h1>' in html


def test_render_unhealthy_report_shows_unhealthy():
    probes = [ProbeResult(name="db", status=ProbeStatus.UNHEALTHY, error="down")]
    report = _make_report(probes)
    html = render_dashboard(report, stream_url="/health/status/stream")
    assert "Unhealthy" in html


def test_render_healthy_header_class():
    report = _make_report([ProbeResult(name="db", status=ProbeStatus.HEALTHY)])
    html = render_dashboard(report, stream_url="/health/status/stream")
    assert "header healthy" in html


def test_render_unhealthy_header_class():
    probes = [ProbeResult(name="db", status=ProbeStatus.UNHEALTHY, error="down")]
    report = _make_report(probes)
    html = render_dashboard(report, stream_url="/health/status/stream")
    assert "header unhealthy" in html


# ---------------------------------------------------------------------------
# render_dashboard — probe cards
# ---------------------------------------------------------------------------

def test_render_healthy_probe_card_class():
    probes = [ProbeResult(name="db", status=ProbeStatus.HEALTHY)]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert 'probe-card healthy' in html


def test_render_unhealthy_probe_card_class():
    probes = [ProbeResult(name="db", status=ProbeStatus.UNHEALTHY, error="timeout")]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert 'probe-card unhealthy' in html


def test_render_error_message_shown_when_unhealthy():
    probes = [ProbeResult(name="db", status=ProbeStatus.UNHEALTHY, error="Connection refused")]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "Connection refused" in html


def test_render_error_hidden_when_healthy():
    probes = [ProbeResult(name="db", status=ProbeStatus.HEALTHY)]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    # The error div is present but hidden via style="display:none"
    assert 'style="display:none"' in html


def test_render_optional_badge_for_non_critical_probe():
    probes = [ProbeResult(name="cache", status=ProbeStatus.HEALTHY, critical=False)]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "optional" in html


def test_render_no_optional_badge_for_critical_probe():
    probes = [ProbeResult(name="db", status=ProbeStatus.HEALTHY, critical=True)]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    # The CSS always contains the class name; check the rendered element is absent
    assert 'badge-optional">optional</span>' not in html


# ---------------------------------------------------------------------------
# render_dashboard — details table
# ---------------------------------------------------------------------------

def test_render_details_keys_present():
    probes = [ProbeResult(
        name="db",
        status=ProbeStatus.HEALTHY,
        details={"version": "16.2", "active_connections": 5},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "Version" in html
    assert "Active Connections" in html


def test_render_details_values_present():
    probes = [ProbeResult(
        name="db",
        status=ProbeStatus.HEALTHY,
        details={"version": "16.2", "active_connections": 5},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "16.2" in html
    assert "5" in html


def test_render_error_rate_formatted_as_percentage():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.HEALTHY,
        details={"error_rate": 0.025},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "2.50%" in html


def test_render_ms_field_formatted_with_unit():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.HEALTHY,
        details={"avg_rtt_ms": 45.5},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "45.50 ms" in html


def test_render_none_detail_values_skipped():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.HEALTHY,
        details={"present": "yes", "missing": None},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    markup = html.split('<script type="application/json"')[0]  # the embedded data keeps raw details
    assert "present" in markup.lower()
    # None values are not rendered
    assert "missing" not in markup.lower()


def test_render_no_details_table_when_details_empty():
    probes = [ProbeResult(name="mem", status=ProbeStatus.HEALTHY, details={})]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    # The CSS always contains the class name; check no table element is rendered
    assert '<table class="details-table">' not in html


# ---------------------------------------------------------------------------
# render_dashboard — timestamp and SSE
# ---------------------------------------------------------------------------

def test_render_checked_at_timestamp():
    html = render_dashboard(_make_report(), stream_url="/health/status/stream")
    assert "2024-06-01" in html


def test_render_stream_url_embedded():
    html = render_dashboard(_make_report(), stream_url="/ops/health/status/stream")
    assert "/ops/health/status/stream" in html


def test_render_sse_script_included():
    html = render_dashboard(_make_report(), stream_url="/health/status/stream")
    assert "EventSource" in html


# ---------------------------------------------------------------------------
# render_dashboard — HTML escaping
# ---------------------------------------------------------------------------

def test_render_probe_name_escaped():
    probes = [ProbeResult(name="<script>alert(1)</script>", status=ProbeStatus.HEALTHY)]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    # The page always has a <script> tag for the SSE JS; check the payload itself is escaped
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_render_error_message_escaped():
    probes = [ProbeResult(
        name="db",
        status=ProbeStatus.UNHEALTHY,
        error='<img src=x onerror="alert(1)">',
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert '<img src=x' not in html


# ---------------------------------------------------------------------------
# GET /health/dashboard — HTTP endpoint
# ---------------------------------------------------------------------------

def test_dashboard_endpoint_returns_200():
    app = FastAPI()
    registry = HealthRegistry(app, poll_interval_ms=None)
    registry.add(NoOpProbe(name="mem"))
    client = TestClient(app)
    resp = client.get("/health/dashboard")
    assert resp.status_code == 200


def test_dashboard_endpoint_content_type_html():
    app = FastAPI()
    registry = HealthRegistry(app, poll_interval_ms=None)
    registry.add(NoOpProbe(name="mem"))
    client = TestClient(app)
    resp = client.get("/health/dashboard")
    assert "text/html" in resp.headers["content-type"]


def test_dashboard_endpoint_contains_probe_name():
    app = FastAPI()
    registry = HealthRegistry(app, poll_interval_ms=None)
    registry.add(NoOpProbe(name="my-service"))
    client = TestClient(app)
    resp = client.get("/health/dashboard")
    assert "my-service" in resp.text


def test_dashboard_endpoint_respects_custom_prefix():
    app = FastAPI()
    registry = HealthRegistry(app, prefix="/ops/health", poll_interval_ms=None)
    registry.add(NoOpProbe(name="mem"))
    client = TestClient(app)
    assert client.get("/ops/health/dashboard").status_code == 200
    assert client.get("/health/dashboard").status_code == 404


# ---------------------------------------------------------------------------
# dashboard=False — opt out
# ---------------------------------------------------------------------------

def test_dashboard_false_omits_route():
    app = FastAPI()
    HealthRegistry(app, dashboard=False, poll_interval_ms=None)
    client = TestClient(app)
    assert client.get("/health/dashboard").status_code == 404


def test_dashboard_true_registers_route():
    app = FastAPI()
    HealthRegistry(app, dashboard=True, poll_interval_ms=None)
    client = TestClient(app)
    assert client.get("/health/dashboard").status_code == 200


def test_dashboard_default_is_enabled():
    app = FastAPI()
    HealthRegistry(app, poll_interval_ms=None)
    client = TestClient(app)
    assert client.get("/health/dashboard").status_code == 200


# ---------------------------------------------------------------------------
# probe count summary
# ---------------------------------------------------------------------------

def test_dashboard_shows_probe_count_summary():
    app = FastAPI()
    registry = HealthRegistry(app, poll_interval_ms=None)
    registry.add(NoOpProbe(name="a"))
    registry.add(NoOpProbe(name="b"))
    client = TestClient(app)
    resp = client.get("/health/dashboard")
    # Should show "2 / 2 probes healthy" or similar
    assert "2" in resp.text


# ---------------------------------------------------------------------------
# render_dashboard — probe timestamps (last_error_at / last_success_at)
# ---------------------------------------------------------------------------

def test_render_last_error_at_not_in_details_table():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.UNHEALTHY,
        error="failing",
        details={"error_count": 5, "last_error_at": "2026-03-31T14:32:01+00:00"},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    # Should NOT appear as a table row label
    assert "Last Error At" not in html


def test_render_last_success_at_not_in_details_table():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.UNHEALTHY,
        error="failing",
        details={"error_count": 5, "last_success_at": "2026-03-31T12:00:00+00:00"},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "Last Success At" not in html


def test_render_timestamps_div_always_present():
    probes = [ProbeResult(name="api", status=ProbeStatus.HEALTHY)]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert 'class="probe-timestamps"' in html


def test_render_timestamps_div_hidden_when_no_timestamps():
    probes = [ProbeResult(name="api", status=ProbeStatus.HEALTHY)]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert 'probe-timestamps" style="display:none"' in html


def test_render_last_error_at_shown_in_timestamps_div():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.UNHEALTHY,
        error="failing",
        details={"last_error_at": "2026-03-31T14:32:01+00:00"},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "last error: 2026-03-31 14:32:01 UTC" in html


def test_render_last_success_at_shown_in_timestamps_div():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.UNHEALTHY,
        error="failing",
        details={"last_success_at": "2026-03-31T12:00:00+00:00"},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "last success: 2026-03-31 12:00:00 UTC" in html


def test_render_error_count_btn_when_last_error_present():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.UNHEALTHY,
        error="failing",
        details={"error_count": 3, "last_error": "HTTP 500"},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert 'class="error-count-btn"' in html
    assert 'data-error="HTTP 500"' in html



def test_render_tooltip_uses_no_scroll_offset():
    html = render_dashboard(_make_report(), stream_url="/health/status/stream")
    assert "window.scrollY" not in html


# ---------------------------------------------------------------------------
# XSS: detail keys and values are HTML-escaped in server-side rendering
# ---------------------------------------------------------------------------

def test_detail_key_with_html_is_escaped():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.UNHEALTHY,
        details={"<script>alert(1)</script>": "value"},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "<script>alert(1)</script>" not in html
    assert "&lt;Script&gt;Alert(1)&lt;/Script&gt;" in html


def test_detail_value_with_html_is_escaped():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.UNHEALTHY,
        details={"info": "<img src=x onerror='alert(1)'>"},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert "<img src=x" not in html
    assert "&lt;img" in html


def test_detail_key_quotes_are_escaped():
    probes = [ProbeResult(
        name="api",
        status=ProbeStatus.UNHEALTHY,
        details={'"quoted_key"': "value"},
    )]
    html = render_dashboard(_make_report(probes), stream_url="/health/status/stream")
    assert '"quoted_key"' not in html
    assert "&quot;" in html


# ---------------------------------------------------------------------------
# Per-route breakdown, live summary, stream URL under a prefix
# ---------------------------------------------------------------------------

def _report_with_routes(routes: dict) -> HealthReport:
    probe = ProbeResult(name="request_metrics", status=ProbeStatus.HEALTHY, details={"routes": routes})
    return HealthReport.from_results([probe])


def test_routes_breakdown_rendered_as_table():
    html = render_dashboard(
        _report_with_routes({"/users/{id}": {"request_count": 4, "error_count": 1, "error_rate": 0.25, "p95_rtt_ms": 9.5}}),
        stream_url="/health/status/stream",
    )
    assert '<table class="routes-table">' in html
    assert "<td>/users/{id}</td><td>4</td><td>1</td><td>25.00%</td><td>9.50 ms</td>" in html


def test_routes_breakdown_is_escaped():
    html = render_dashboard(_report_with_routes({"/<script>": {"request_count": 1}}), stream_url="/s")
    assert "<td>/&lt;script&gt;</td>" in html
    assert "<td>/<script></td>" not in html


def test_empty_routes_breakdown_renders_dash():
    html = render_dashboard(_report_with_routes({}), stream_url="/s")
    markup = html.split("<script>")[0]  # the embedded JS contains the table template too
    assert '<table class="routes-table">' not in markup


def test_routes_section_comes_before_the_probe_cards():
    # With many probes the cards run thousands of pixels; routes placed after
    # them were out of sight.
    html = render_dashboard(_report_with_routes({"/a": {"request_count": 1}}), stream_url="/s")
    assert html.index('class="tape"') < html.index('id="routes"') < html.index('id="probe-summary"')


def test_lanes_and_cards_carry_the_description_for_the_filter():
    probe = ProbeResult(name="get_user", status=ProbeStatus.NO_DATA, description='GET /users/{id} "x" <b>')
    html = render_dashboard(HealthReport.from_results([probe]), stream_url="/s")
    attr = 'data-description="GET /users/{id} &quot;x&quot; &lt;b&gt;"'
    assert html.count(attr) == 2  # the lane and the card


def test_probe_without_description_gets_an_empty_attribute():
    html = render_dashboard(_make_report(), stream_url="/s")
    assert html.count('data-description=""') == 2


def test_summary_has_an_id_and_live_update_hooks():
    html = render_dashboard(HealthReport.from_results([]), stream_url="/s")
    assert 'id="probe-summary"' in html
    for hook in ("function summaryText", "function drawRoutes", "function probeSetChanged", "probe-summary"):
        assert hook in html


@pytest.mark.parametrize("root_path", ["/api", "/api/"])
def test_stream_url_includes_root_path(root_path):
    app = FastAPI()
    HealthRegistry(app)
    html = TestClient(app, root_path=root_path).get("/health/dashboard").text
    assert 'data-stream-url="/api/health/status/stream?view=dashboard"' in html


def test_stream_url_when_registry_app_is_mounted():
    outer, inner = FastAPI(), FastAPI()
    HealthRegistry(inner)
    outer.mount("/svc", inner)
    html = TestClient(outer).get("/svc/health/dashboard").text
    assert 'data-stream-url="/svc/health/status/stream?view=dashboard"' in html


def test_stream_url_without_prefix_is_unchanged():
    app = FastAPI()
    HealthRegistry(app)
    assert 'data-stream-url="/health/status/stream?view=dashboard"' in TestClient(app).get("/health/dashboard").text


# ---------------------------------------------------------------------------
# Custom renderer signatures
# ---------------------------------------------------------------------------

def _dashboard_text(renderer) -> tuple[int, str]:
    app = FastAPI()
    registry = HealthRegistry(app, dashboard=renderer)
    registry.set_maintenance()
    resp = TestClient(app, raise_server_exceptions=False).get("/health/dashboard")
    return resp.status_code, resp.text


def test_documented_one_arg_renderer():
    assert _dashboard_text(lambda report: f"<p>{report.status.value}</p>") == (200, "<p>healthy</p>")


def test_two_arg_renderer_still_receives_maintenance():
    assert _dashboard_text(lambda report, maintenance: f"<p>{maintenance}</p>") == (200, "<p>True</p>")


def test_var_positional_renderer_receives_both():
    assert _dashboard_text(lambda *args: f"<p>{len(args)}</p>") == (200, "<p>2</p>")


def test_callable_object_renderer():
    class Renderer:
        def __call__(self, report):
            return "<p>obj</p>"

    assert _dashboard_text(Renderer()) == (200, "<p>obj</p>")
