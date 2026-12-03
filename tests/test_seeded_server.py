"""The browser pass's seeded server sends nothing anywhere, however it is started.

Under regression-kit's live_app fixture the server's environment is scrubbed
(inherit_env=False), but its docstring also shows a by-hand command, and a shell
that holds NTFY_TOKEN would then have sent the fictional requests as real approval
pushes (review of #29, C5). The token is a fake.
"""

import asyncio
from unittest.mock import patch

from api_proxy import notifications


def test_the_seeded_server_sends_no_push_even_with_ntfy_token_set(monkeypatch, tmp_path):
    from api_proxy.main import app
    from tests.functional import seeded_server

    paths_before = [getattr(r, "path", None) for r in app.router.routes]
    monkeypatch.setenv(notifications.NTFY_TOKEN_ENV, "fake-ntfy-token-900000")
    notifications.reset_notification_state()
    sent = []

    async def record(url, headers, body):
        sent.append(url)

    async def no_server(self, *args, **kwargs):
        await asyncio.sleep(0.05)  # let the seeded requests be queued and announced

    from api_proxy import config as config_module
    from api_proxy.confirmation import reset_confirmation_handler
    from api_proxy.web_confirmation import reset_web_queue

    routes_before, config_before = list(app.router.routes), config_module._config
    try:
        with patch.object(notifications, "_send", record), patch("uvicorn.Server.serve", no_server):
            asyncio.run(seeded_server.serve(0, tmp_path))
    finally:
        app.router.routes[:] = routes_before
        config_module._config = config_before
        reset_confirmation_handler()
        reset_web_queue()
    assert sent == []
    # Review of #29, round 2, U7: serve() mounts the approval routes on the shared app
    # and sets a web-confirm Config; the test must leave neither behind.
    assert [getattr(r, "path", None) for r in app.router.routes] == paths_before
