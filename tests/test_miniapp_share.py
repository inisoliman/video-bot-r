"""Offline contract tests for the Mini App prepared-message share path."""

import hashlib
import hmac
import json
import os
import sys
import unittest
from types import SimpleNamespace
from urllib.parse import quote
from unittest import mock

from flask import Flask
import telebot
from telebot import apihelper

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    from . import support
except ImportError:
    import support

import miniapp

BOT_TOKEN = "123456:SHARE-BOT-TOKEN"
NOW = 1_700_000_000


def signed_init_data(user_id=500):
    fields = {
        "auth_date": str(NOW),
        "query_id": "share-query",
        "user": json.dumps({"id": user_id, "first_name": "عضو"}, ensure_ascii=False),
    }
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return "&".join([f"{key}={quote(fields[key], safe='')}" for key in sorted(fields)]
                    + [f"hash={digest}"])


class ShareBot:
    def __init__(self, prepared=None, error=None):
        self.prepared_calls = []
        self.prepared = prepared if prepared is not None else SimpleNamespace(id="prepared-1")
        self.error = error

    def save_prepared_inline_message(self, user_id, result, **kwargs):
        if self.error:
            raise self.error
        self.prepared_calls.append((user_id, result, kwargs))
        return self.prepared


class ShareApiTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.app = Flask("miniapp-share-test")
        self.bot = ShareBot()
        with mock.patch.dict(os.environ, {
            "BOT_TOKEN": BOT_TOKEN,
            "APP_URL": "https://example.invalid",
        }, clear=False), mock.patch.object(miniapp, "_now", return_value=NOW):
            self.assertTrue(miniapp.register_miniapp(self.app, self.bot))
        self.client = self.app.test_client()

    def post(self, payload):
        with mock.patch.dict(os.environ, {
            "BOT_TOKEN": BOT_TOKEN,
            "APP_URL": "https://example.invalid",
        }, clear=False), mock.patch.object(miniapp, "_now", return_value=NOW):
            return self.client.post("/app/api/share-message", json=payload)

    def test_valid_init_data_returns_only_prepared_id(self):
        response = self.post({"initData": signed_init_data()})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"prepared_message_id": "prepared-1"})
        self.assertEqual(len(self.bot.prepared_calls), 1)
        user_id, result, options = self.bot.prepared_calls[0]
        self.assertEqual(user_id, 500)
        self.assertTrue(options["allow_user_chats"])
        self.assertTrue(options["allow_group_chats"])
        payload = result.to_dict()
        self.assertEqual(payload["type"], "article")
        self.assertIn("https://example.invalid/app", payload["input_message_content"]["message_text"])
        self.assertNotIn("BOT_TOKEN", response.get_data(as_text=True))

    def test_installed_telebot_serializes_prepared_message_without_network(self):
        app = Flask("miniapp-share-real-sdk")
        bot = telebot.TeleBot(BOT_TOKEN, threaded=False)
        telegram_result = {"id": "prepared-sdk-1", "expiration_date": NOW + 3600}
        with mock.patch.dict(os.environ, {
            "BOT_TOKEN": BOT_TOKEN,
            "APP_URL": "https://example.invalid",
        }, clear=False), mock.patch.object(miniapp, "_now", return_value=NOW), \
                mock.patch.object(apihelper, "save_prepared_inline_message",
                                  return_value=telegram_result) as save_prepared:
            self.assertTrue(miniapp.register_miniapp(app, bot))
            response = app.test_client().post(
                "/app/api/share-message", json={"initData": signed_init_data()})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"prepared_message_id": "prepared-sdk-1"})
        token, user_id, inline_result = save_prepared.call_args.args
        self.assertEqual((token, user_id), (BOT_TOKEN, 500))
        serialized = inline_result.to_dict()
        self.assertEqual(serialized["type"], "article")
        self.assertIn("https://example.invalid/app",
                      serialized["input_message_content"]["message_text"])
        self.assertTrue(save_prepared.call_args.kwargs["allow_user_chats"])
        self.assertTrue(save_prepared.call_args.kwargs["allow_group_chats"])

    def test_invalid_init_data_does_not_call_telegram(self):
        response = self.post({"initData": "tampered"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.bot.prepared_calls, [])

    def test_missing_bot_or_prepared_id_is_not_success(self):
        app = Flask("miniapp-share-no-bot")
        with mock.patch.dict(os.environ, {"BOT_TOKEN": BOT_TOKEN, "APP_URL": "https://example.invalid"}, clear=False):
            self.assertTrue(miniapp.register_miniapp(app))
            with mock.patch.object(miniapp, "_now", return_value=NOW):
                response = app.test_client().post(
                    "/app/api/share-message", json={"initData": signed_init_data()})
            self.assertEqual(response.status_code, 503)

        self.bot.prepared = SimpleNamespace(id=None)
        response = self.post({"initData": signed_init_data()})
        self.assertEqual(response.status_code, 502)

    def test_telegram_failure_is_a_generic_error(self):
        app = Flask("miniapp-share-failure")
        bot = ShareBot(error=RuntimeError("network details"))
        with mock.patch.dict(os.environ, {"BOT_TOKEN": BOT_TOKEN, "APP_URL": "https://example.invalid"}, clear=False):
            self.assertTrue(miniapp.register_miniapp(app, bot))
            with mock.patch.object(miniapp, "_now", return_value=NOW):
                response = app.test_client().post(
                    "/app/api/share-message", json={"initData": signed_init_data()})
            self.assertEqual(response.status_code, 502)
        self.assertNotIn("network details", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
