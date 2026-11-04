"""Tag once per user/thread without waking on channel alerts."""
import json
import os
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from gateway.run import GatewayRunner
from plugins.platforms.mattermost.adapter import MattermostAdapter, _apply_yaml_config


def posted(post_id, message, *, root="", sender="alice", channel="alerts", props=None, channel_type="O"):
    post = {"id": post_id, "message": message, "root_id": root, "user_id": sender,
            "channel_id": channel, "props": props or {}}
    return {"event": "posted", "data": {"post": json.dumps(post), "channel_type": channel_type}}


def adapter(*, enabled=True, reply_mode="thread"):
    instance = MattermostAdapter(PlatformConfig(enabled=True, token="test-token", extra={
        "url": "https://mm.example.com", "require_mention": True,
        "free_response_channels": "", "thread_followups": enabled, "reply_mode": reply_mode,
    }))
    instance._bot_user_id, instance._bot_username = "bot_id", "hermes"
    instance.set_authorization_check(lambda *_args, **_kwargs: True)
    instance.handle_message = AsyncMock()
    return instance


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_thread", [False, True])
@pytest.mark.parametrize("mention", ["@hermes", "@bot_id", "@HERMES"])
async def test_tag_once_accepts_same_users_thread_replies_after_restart(existing_thread, mention):
    first = adapter()
    root = "incident" if existing_thread else "invitation"
    await first._handle_ws_event(posted("invitation", f"{mention} investigate", root=root if existing_thread else ""))
    assert first.handle_message.await_args.args[0].text == "investigate"
    await first._handle_ws_event(posted("reply", "and this?", root=root))
    assert first.handle_message.await_count == 2
    assert first.handle_message.await_args.args[0].source.thread_id == root

    restarted = adapter()
    await restarted._handle_ws_event(posted("later", "one more question", root=root))
    assert restarted.handle_message.await_args.args[0].text == "one more question"


@pytest.mark.asyncio
@pytest.mark.parametrize("variation", [
    {"root": "different-thread"},
    {"sender": "bob"},
    {"channel": "other-alerts"},
    {"root": ""},
    {"props": {"from_webhook": "true"}},
    {"props": {"from_bot": "true"}},
    {"props": {"from_webhook": True}},
])
async def test_tag_once_does_not_admit_other_threads_users_or_automated_posts(variation):
    instance = adapter()
    await instance._handle_ws_event(posted("invitation", "@hermes investigate", root="incident"))
    instance.handle_message.reset_mock()
    fields = {"root": "incident", **variation}
    await instance._handle_ws_event(posted("ignored", "an alert or unrelated reply", **fields))
    instance.handle_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("invitation", [
    {"message": "@hermes-ops investigate"},
    {"message": "@hermes2 investigate"},
    {"message": "investigate"},
    {"props": {"from_webhook": "true"}},
    {"props": {"from_bot": "true"}},
    {"props": {"from_bot": True}},
])
async def test_only_an_explicit_non_automated_mention_opens_followups(invitation):
    instance = adapter()
    fields = {"message": "@hermes investigate", **invitation}
    await instance._handle_ws_event(posted("invitation", root="incident", **fields))
    instance.handle_message.reset_mock()
    await instance._handle_ws_event(posted("reply", "untagged followup", root="incident"))
    instance.handle_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, "false", None])
async def test_disabled_feature_still_requires_each_mention(enabled):
    instance = adapter(enabled=enabled)
    await instance._handle_ws_event(posted("invitation", "@hermes investigate", root="incident"))
    instance.handle_message.reset_mock()
    await instance._handle_ws_event(posted("reply", "untagged followup", root="incident"))
    instance.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_allowed_channels_remains_authoritative_for_existing_invitation():
    instance = adapter()
    await instance._handle_ws_event(posted("invitation", "@hermes investigate", root="incident"))
    instance.config.extra["allowed_channels"] = ["other-channel"]
    instance.handle_message.reset_mock()
    await instance._handle_ws_event(posted("reply", "untagged followup", root="incident"))
    await instance._handle_ws_event(posted("tagged", "@hermes investigate", root="incident"))
    instance.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_dm_needs_no_tag_and_does_not_invite_channel_followups():
    instance = adapter()
    await instance._handle_ws_event(posted("dm", "@hermes investigate", root="incident", channel_type="D"))
    assert instance.handle_message.await_count == 1
    instance.handle_message.reset_mock()
    await instance._handle_ws_event(posted("reply", "untagged followup", root="incident"))
    instance.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_thread_can_continue_with_flat_reply_mode():
    instance = adapter(reply_mode="off")
    await instance._handle_ws_event(posted("invitation", "@hermes investigate", root="incident"))
    await instance._handle_ws_event(posted("reply", "untagged followup", root="incident"))
    assert instance.handle_message.await_count == 2


def test_yaml_setting_reaches_adapter_without_an_environment_variable(monkeypatch):
    monkeypatch.delenv("MATTERMOST_THREAD_FOLLOWUPS", raising=False)
    extra = _apply_yaml_config({}, {"thread_followups": True})
    assert extra is not None
    assert extra["thread_followups"] is True
    assert "MATTERMOST_THREAD_FOLLOWUPS" not in os.environ


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization", [False, None])
async def test_rejected_or_unknown_sender_cannot_record_an_invitation(authorization):
    instance = adapter()
    instance.set_authorization_check(lambda *_args, **_kwargs: authorization)
    await instance._handle_ws_event(posted("invitation", "@hermes investigate", root="incident"))
    instance.set_authorization_check(lambda *_args, **_kwargs: True)
    instance.handle_message.reset_mock()
    await instance._handle_ws_event(posted("reply", "untagged followup", root="incident"))
    instance.handle_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_thread", [False, True])
async def test_native_admission_runs_followup_but_not_alert_and_checks_current_authorization(tmp_path, monkeypatch, existing_thread):
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.base import SendResult
    from gateway.session_authority import initialize_session_authority
    from gateway.session_results import execution_result
    from tests.waiting import async_wait_until

    monkeypatch.setenv("MATTERMOST_ALLOWED_USERS", "alice")
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    instance = adapter()
    # Exercise the real adapter, auth gate, FIFO and reply dispatch, not a mocked admission.
    instance.handle_message = MattermostAdapter.handle_message.__get__(instance)
    instance.gateway_runner, runner.adapters = runner, {Platform.MATTERMOST: instance}
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="mm-followups")
    runner._wire_adapter_handlers(instance)
    turns, replies = [], []

    async def turn(event, *_args, **_kwargs):
        turns.append((event.text, event.source.thread_id))
        execution_result.get()["result"] = {"final_response": "ok", "messages": []}
        return "ok"

    async def send(chat_id, content, **_kwargs):
        replies.append(content)
        return SendResult(success=True, message_id="reply")

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    monkeypatch.setattr(instance, "send", send)
    root = "incident" if existing_thread else "invitation"
    try:
        await instance._handle_ws_event(posted("invitation", "@hermes investigate", root=root if existing_thread else ""))
        await async_wait_until(lambda: len(replies) == 1, timeout=20, what="tagged channel reply")
        await instance._handle_ws_event(posted("alert", "system alert", root=root, props={"from_webhook": "true"}))
        await instance._handle_ws_event(posted("followup", "check again", root=root))
        await async_wait_until(lambda: len(replies) == 2, timeout=20, what="untagged thread reply")
        # A remembered invitation is not authorization; revocation takes effect immediately.
        monkeypatch.setenv("MATTERMOST_ALLOWED_USERS", "bob")
        await instance._handle_ws_event(posted("revoked", "must not run", root=root))
        assert turns == [("investigate", root), ("check again", root)]
        assert replies == ["ok", "ok"]
    finally:
        authority.db.close()
