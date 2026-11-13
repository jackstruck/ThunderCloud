from __future__ import annotations

import asyncio
import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from scripts import telegram_credentials


class FakeClient:
    def __init__(self):
        self.session = SimpleNamespace(save=lambda: "test-session")
        self.sent_to = None
        self.signed_in_with = None
        self.disconnected = False
        self.qr_requested = False

    async def connect(self):
        pass

    async def send_code_request(self, phone):
        self.sent_to = phone
        return SimpleNamespace(type=type("SentCodeTypeApp", (), {})(),
                               phone_code_hash="test-hash")

    async def sign_in(self, **kwargs):
        self.signed_in_with = kwargs

    async def qr_login(self):
        self.qr_requested = True
        return SimpleNamespace(url="tg://login?token=test",
                               wait=AsyncMock(return_value=None),
                               recreate=AsyncMock(return_value=None))

    async def get_messages(self, _channel, limit):
        assert limit == 1
        return []

    async def disconnect(self):
        self.disconnected = True


class CredentialLoginTests(unittest.TestCase):
    def test_app_delivery_is_explained_and_session_is_saved(self):
        fake = FakeClient()
        stored = []
        values = {"channel-id":"4465483202","api-id":"30467223",
                  "api-hash":"a"*32}
        output = io.StringIO()
        with patch.object(telegram_credentials.secretmanager,"SecretManagerServiceClient"), \
             patch.object(telegram_credentials,"read_secret",side_effect=lambda _c,_p,k:values[k]), \
             patch.object(telegram_credentials,"add_secret",side_effect=lambda _c,_p,k,v:stored.append((k,v)) or "1"), \
             patch.object(telegram_credentials,"resolve_channel",new_callable=AsyncMock,return_value=object()), \
             patch("builtins.input",return_value="+10000000000"), \
             patch.object(telegram_credentials,"getpass",return_value="12345"), \
             patch("telethon.TelegramClient",return_value=fake), \
             redirect_stdout(output):
            asyncio.run(telegram_credentials.login("test-project"))
        self.assertEqual(fake.sent_to,"+10000000000")
        self.assertEqual(fake.signed_in_with["phone_code_hash"],"test-hash")
        self.assertEqual(stored,[("session","test-session")])
        self.assertTrue(fake.disconnected)
        self.assertIn("verified Telegram service chat",output.getvalue())
        self.assertNotIn("12345",output.getvalue())
        self.assertNotIn("test-session",output.getvalue())

    def test_qr_login_uses_app_scanner_and_stores_verified_session(self):
        fake = FakeClient()
        stored = []
        values = {"channel-id":"4465483202","api-id":"30467223",
                  "api-hash":"a"*32}
        qr_image = SimpleNamespace(
            add_data=lambda _value:None,
            make=lambda **_kwargs:None,
            make_image=lambda **_kwargs:SimpleNamespace(
                save=lambda path:Path(path).write_bytes(b"test PNG")))
        output = io.StringIO()
        with patch.object(telegram_credentials.secretmanager,"SecretManagerServiceClient"), \
             patch.object(telegram_credentials,"read_secret",side_effect=lambda _c,_p,k:values[k]), \
             patch.object(telegram_credentials,"add_secret",side_effect=lambda _c,_p,k,v:stored.append((k,v)) or "1"), \
             patch.object(telegram_credentials,"resolve_channel",new_callable=AsyncMock,return_value=object()), \
             patch("telethon.TelegramClient",return_value=fake), \
             patch("qrcode.QRCode",return_value=qr_image), \
             patch.object(telegram_credentials.subprocess,"Popen") as open_image, \
             redirect_stdout(output):
            asyncio.run(telegram_credentials.qr_login("test-project"))
        self.assertTrue(fake.qr_requested)
        self.assertTrue(fake.disconnected)
        self.assertEqual(stored,[("session","test-session")])
        self.assertIn("Settings > Devices",output.getvalue())
        self.assertNotIn("test-session",output.getvalue())
        preview_path = Path(open_image.call_args.args[0][-1])
        self.assertFalse(preview_path.exists())


if __name__ == "__main__":
    unittest.main()
