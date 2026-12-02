"""Behavior tests for bot menus."""

import asyncio
import importlib
import types
from unittest.mock import AsyncMock

from tests.bot_fixtures import TelegramTestCase


class MenusTests(TelegramTestCase):
    def test_blocked_plan_offers_discussion_in_plan_and_command_menu(self):
        from ai_agent.bot import menus, planning
        from ai_agent.plan_state import render_plan
        from tests.test_verification_dispatch import state

        plan = state()
        message = types.SimpleNamespace(reply_text=AsyncMock())
        update = types.SimpleNamespace(
            effective_chat=types.SimpleNamespace(id=123), message=message
        )
        context = types.SimpleNamespace(
            user_data={"pending_plan": plan},
            bot=types.SimpleNamespace(send_message=AsyncMock()),
        )
        asyncio.run(planning._reply_plan(update, plan, render_plan(plan)))
        asyncio.run(menus.more(update, context))
        for sent in (message.reply_text, context.bot.send_message):
            markup = sent.await_args.kwargs["reply_markup"]
            options = {
                button.callback_data: button.text
                for row in markup.inline_keyboard
                for button in row
            }
            self.assertNotIn("command:approve", options)
            self.assertEqual(options["command:discuss"], "Revise plan")

    def test_more_carries_the_full_reference(self) -> None:
        """Detail removed from /help must still be reachable via /more."""
        telegram_bot = importlib.import_module("ai_agent.bot.menus")

        update = types.SimpleNamespace(
            effective_chat=types.SimpleNamespace(id=123), message=object()
        )
        context = types.SimpleNamespace(
            user_data={}, bot=types.SimpleNamespace(send_message=AsyncMock())
        )

        asyncio.run(telegram_bot.more(update, context))

        more_text = context.bot.send_message.await_args.kwargs["text"]

        for detail in (
            "/planner",
            "/agent",
            "/fixpr",
            "/verbosity",
            "/showplan",
            "/core release",
            "/repo_add",
            "active project",
        ):
            self.assertIn(detail, more_text)
