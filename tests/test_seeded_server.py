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
    from tests.functional import seeded_server

    monkeypatch.setenv(notifications.NTFY_TOKEN_ENV, "fake-ntfy-token-900000")
    notifications.reset_notification_state()
    sent = []

    async def record(url, headers, body):
        sent.append(url)

    async def no_server(self, *args, **kwargs):
        await asyncio.sleep(0.05)  # let the seeded requests be queued and announced

    with patch.object(notifications, "_send", record), patch("uvicorn.Server.serve", no_server):
        asyncio.run(seeded_server.serve(0, tmp_path))
    assert sent == []
