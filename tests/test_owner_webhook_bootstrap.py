"""Owner-only Telegram webhook readiness: no messages or new scheduler."""
from unittest.mock import Mock

from services import telegram_owner as bot


def configure(monkeypatch):
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "synthetic-test-bot-token")


def test_same_domain_registered_requires_no_changes(monkeypatch):
    configure(monkeypatch)
    api = Mock(return_value={"url": "https://ashbel-os-production.up.railway.app/api/telegram/owner-webhook",
                             "max_connections": 1})
    monkeypatch.setattr(bot, "_api", api)
    register = Mock(side_effect=AssertionError("no provider write should happen"))
    monkeypatch.setattr(bot, "register_webhook", register)
    assert bot.ensure_owner_webhook("ashbel-os-production.up.railway.app") == "verified"
    api.assert_called_once_with("getWebhookInfo")
    register.assert_not_called()


def test_unregistered_owner_only_webhook_can_be_repaired_once(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setattr(bot, "_api", Mock(return_value={"url": "", "max_connections": 40}))
    register = Mock()
    monkeypatch.setattr(bot, "register_webhook", register)
    assert bot.ensure_owner_webhook("ashbel-os-production.up.railway.app") == "registered_and_verified"
    register.assert_called_once_with("ashbel-os-production.up.railway.app")


def test_foreign_webhook_never_overwritten(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setattr(bot, "_api", Mock(return_value={
        "url": "https://other-service.example.net/api/telegram/owner-webhook",
        "max_connections": 1
    }))
    register = Mock(side_effect=AssertionError("must not mutate foreign webhook"))
    monkeypatch.setattr(bot, "register_webhook", register)
    assert bot.ensure_owner_webhook("ashbel-os-production.up.railway.app") == "blocked_other_webhook"
    register.assert_not_called()


def test_disabled_bot_does_not_call_provider(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ENABLED", "false")
    api = Mock(side_effect=AssertionError("no provider call"))
    monkeypatch.setattr(bot, "_api", api)
    assert bot.ensure_owner_webhook("ashbel-os-production.up.railway.app") == "disabled"
    api.assert_not_called()


def test_legacy_path_in_same_service_can_be_migrated_without_messages(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setattr(bot, "_api", Mock(return_value={
        "url": "https://ashbel-os-production.up.railway.app/api/telegram/webhook",
        "max_connections": 40
    }))
    register = Mock()
    monkeypatch.setattr(bot, "register_webhook", register)
    assert bot.ensure_owner_webhook("ashbel-os-production.up.railway.app") == "registered_and_verified"
    register.assert_called_once()
