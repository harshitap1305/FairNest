"""Telemetry can be checked entirely in process without a database or sockets."""

from httpx import ASGITransport, AsyncClient

from app.main import create_app


async def test_prometheus_metrics_have_bounded_labels():
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        await client.get("/api/v1/health/live")
        response = await client.get("/api/v1/metrics")
    assert response.status_code == 200
    assert "fairnest_http_requests_total" in response.text
    assert 'le="+Inf"' in response.text
    assert "user_id=" not in response.text and "path=" not in response.text
