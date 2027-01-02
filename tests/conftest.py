"""
Suite-wide guard: no test may reach the live Anthropic API.

The docstrings promise "all external I/O is mocked", but an un-mocked agent
(e.g. AuditorAgent at Step A) silently made real Claude calls whenever .env
held an ANTHROPIC_API_KEY. Because agent failures are non-fatal, the live
result changed downstream behaviour (Step A re-attestation) and made test
outcomes depend on the machine they ran on.

This fixture blocks any httpx request to api.anthropic.com and fails the test
that made it, naming the URL, so a missing mock is caught immediately.
"""
import httpx
import pytest

_BLOCKED_HOST = "api.anthropic.com"


@pytest.fixture(autouse=True)
def _no_live_anthropic(monkeypatch):
    hits: list[str] = []
    real_async_send = httpx.AsyncClient.send
    real_send = httpx.Client.send

    def _check(request):
        if request.url.host == _BLOCKED_HOST:
            hits.append(str(request.url))
            raise RuntimeError(f"live Anthropic call blocked in tests: {request.url}")

    async def guarded_async_send(self, request, *args, **kwargs):
        _check(request)
        return await real_async_send(self, request, *args, **kwargs)

    def guarded_send(self, request, *args, **kwargs):
        _check(request)
        return real_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", guarded_async_send)
    monkeypatch.setattr(httpx.Client, "send", guarded_send)
    yield
    if hits:
        pytest.fail(
            f"Test attempted {len(hits)} live Anthropic API call(s) — add a mock: {hits}",
            pytrace=False,
        )
