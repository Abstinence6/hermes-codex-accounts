"""Installed Hermes loader and dispatch seams. No running bot/GUI or real credentials."""
import asyncio
from pathlib import Path
from unittest.mock import patch

import test_accounts as fixtures
ROOT = fixtures.ROOT


import unittest

class SurfaceTests(unittest.TestCase):
    setUp = fixtures.AccountsTest.setUp
    tearDown = fixtures.AccountsTest.tearDown

    def load_manager(self):
        from hermes_cli.plugins import PluginManager
        from hermes_cli.plugins_manifest import parse_manifest_file
        manifest = parse_manifest_file(ROOT / 'plugin.yaml', ROOT, 'user', '')
        self.assertIsNotNone(manifest)
        manager = PluginManager(scope_key=str(self.home))
        # Exercise the real directory importer + register(ctx), not a fake PluginContext.
        # Keep the test in-process so the read-only usage network seam can be isolated.
        with patch.object(manager, '_runs_in_plugin_host', return_value=False):
            manager._load_plugin(manifest)
        self.assertTrue(manager._plugins['codex-accounts'].enabled)
        self.addCleanup(manager.unload, 'codex-accounts')
        self.assertIn('codex_accounts', manager._plugin_commands)
        self.assertIn('codex-accounts', manager._plugin_commands)
        return manager

    def test_optional_arguments_do_not_require_desktop_text_input(self):
        manager = self.load_manager()
        from types import SimpleNamespace
        from tui_gateway.command_discovery import _Catalog, _catalog_plugin_commands
        catalog = _Catalog()
        module = SimpleNamespace(get_plugin_commands=lambda: manager._plugin_commands)
        _catalog_plugin_commands(catalog, lambda name: module)
        for name in ('codex_accounts', 'codex-accounts'):
            self.assertEqual('mixed', catalog.commands['/' + name]['argument_mode'])
            self.assertEqual('mixed', manager._plugin_commands[name]['argument_mode'])

    def test_real_loader_desktop_and_tui_dispatch(self):
        from contextlib import nullcontext
        import importlib
        import tui_gateway.methods_tools as server
        import tui_gateway.methods_tools_plugin_commands as commands
        manager = self.load_manager()
        lookup = lambda name: (manager._plugin_commands.get(name) or {}).get('handler')
        for surface in ('desktop', 'tui'):
            # methods_tools is normally rebound onto server globals. Supply host context only;
            # execute its real plugin dispatch/result resolver without booting a gateway server.
            with self.subTest(surface=surface), patch.multiple(commands, create=True,
                    _plugin_command_handler=lookup, _tools_mod=importlib.import_module,
                    _set_session_context=lambda *a, **kw: [], _clear_session_context=lambda tokens: None,
                    _session_source=lambda session: session['source'],
                    _session_home_scope=lambda *a, **kw: nullcontext(),
                    _session_profile_runtime_scope=lambda *a, **kw: nullcontext()), \
                    patch.multiple(server, create=True,
                    _dispatch_plugin_in_profile_scope=commands._dispatch_plugin_in_profile_scope,
                    _str_arg=lambda params, name: params.get(name, ''),
                    _ok=lambda rid, result: {'id': rid, 'result': result}), \
                    patch('hermes_cli.plugins.plugin_command_absent_nowait', side_effect=lambda name: lookup(name) is None), \
                    patch('agent.account_usage._fetch_codex_account_usage_read_only', return_value=None):
                direct = commands._run_plugin_command(lookup('codex_accounts'), '',
                                             {'session_key': surface, 'source': surface}, surface)
                self.assertIn('First — email unavailable', direct)
                reply = server._dispatch_plugin('req', {'session_id': surface},
                                         {'session_key': surface, 'source': surface}, 'codex_accounts', '')
                self.assertIsNotNone(reply)
                self.assertEqual('plugin', reply['result']['type'])
                self.assertIn('First — email unavailable', reply['result']['output'])
                self.assertIn('global preferred', reply['result']['output'])
                selected = server._dispatch_plugin('select', {'session_id': surface},
                                            {'session_key': surface, 'source': surface}, 'codex_accounts', '2')
                self.assertIn('Global preferred', selected['result']['output'])
                refreshed = server._dispatch_plugin('list', {'session_id': surface},
                                             {'session_key': surface, 'source': surface}, 'codex_accounts', 'list')
                self.assertIn('[Active]', refreshed['result']['output'])
                self.assertEqual(1, refreshed['result']['output'].count('[Active]'))

    def test_real_telegram_normalized_dispatch_and_owner_refusal(self):
        from gateway.run_inbound_hooks import GatewayInboundHooksMixin
        from gateway.session import SessionSource
        from gateway.config import Platform
        from hermes_cli.plugin_command_dispatch import invoke_plugin_command
        manager = self.load_manager()
        handler = manager._plugin_commands['codex_accounts']['handler']
        handler.owner_ids = lambda: ['42']

        class Runner(GatewayInboundHooksMixin):
            def _check_slash_access(self, source, command):
                return None  # Test the plugin owner gate after gateway slash admission.

            async def _hm_run_plugin_handler(self, fn, event, source):
                # Real inbound name normalization; authenticated source forwarded through actual
                # plugin call boundary. Not a live Telegram adapter/bot or full gateway lifecycle.
                return invoke_plugin_command(fn, event, source=source, session_key='telegram-test', platform='telegram')

        lookup = lambda name: (manager._plugin_commands.get(name) or {}).get('handler')
        source = SessionSource(platform=Platform.TELEGRAM, chat_id='42', user_id='42')
        before = self.auth.read_bytes()
        with patch('hermes_cli.plugins.get_plugin_command_handler', lookup), \
                patch('agent.account_usage._fetch_codex_account_usage_read_only', return_value=None):
            handled, output, command = asyncio.run(Runner()._hm_dispatch_plugin_command('', source, 'codex_accounts'))
            self.assertTrue(handled)
            self.assertIn('1. First', output)
            source.user_id = '99'
            handled, output, command = asyncio.run(Runner()._hm_dispatch_plugin_command('rename 1 Bad', source, 'codex_accounts'))
            self.assertTrue(handled)
            self.assertIn('owner', output)
        self.assertEqual(before, self.auth.read_bytes())

    def test_loaded_telegram_reset_button_redeems_once_without_confirmation(self):
        import json
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import httpx
        from gateway.config import Platform
        from gateway.session import SessionSource
        from telegram import CallbackQuery, Chat, Message, Update, User
        from telegram.ext import Application, ApplicationHandlerStop

        manager = self.load_manager()
        command = manager._plugin_commands['codex_accounts']['handler']
        command.owner_ids = lambda: ['42']
        source = SessionSource(platform=Platform.TELEGRAM, chat_id='42', user_id='42')
        app = Application.builder().token('123:fake-test-token').build()
        [(factory, plugin_name)] = manager.get_telegram_handler_factories()
        self.assertEqual('codex-accounts', plugin_name)
        factory(app, None)
        handler = app.handlers[-20][0]
        before = self.auth.read_bytes()
        calls = []

        def transport(req):
            calls.append((req.method, req.headers['authorization']))
            payload = {'rate_limit': {'primary_window': {'used_percent': 100}},
                       'rate_limit_reset_credits': {'available_count': 1}}
            return httpx.Response(200, json={'code': 'reset'} if req.method == 'POST' else payload)

        async def click(data, user_id=42, chat_id=42, chat_type='private'):
            message = Message(1, datetime.now(timezone.utc), Chat(chat_id, chat_type))
            query = CallbackQuery('query', User(user_id, 'Test', False), 'chat', message=message, data=data)
            query.set_bot(app.bot)
            update = Update(1, callback_query=query)
            match = handler.check_update(update)
            self.assertTrue(match)
            with self.assertRaises(ApplicationHandlerStop):
                await handler.handle_update(update, app, match, SimpleNamespace())

        async def exercise():
            client = httpx.Client(transport=httpx.MockTransport(transport))
            with patch('httpx.Client', return_value=client), \
                    patch('agent.account_usage._fetch_codex_account_usage_read_only', return_value=None), \
                    patch('telegram.Bot.answer_callback_query', new_callable=AsyncMock) as answer, \
                    patch('telegram.Bot.send_message', new_callable=AsyncMock) as send:
                await command('list', platform='telegram', session_key='tg', session_id='conv', source=source)
                buttons = send.call_args.kwargs['reply_markup'].inline_keyboard
                self.assertEqual('Скинути ліміт', buttons[2][1].text)
                data = buttons[2][1].callback_data
                for kwargs in ({'user_id': 99}, {'chat_id': 99}, {'chat_type': 'group'}):
                    await click(data, **kwargs)
                    self.assertTrue(answer.call_args.kwargs['show_alert'])
                self.assertEqual([], calls)
                send.assert_awaited_once()

                await click(data)
                reply = send.call_args.kwargs
                self.assertEqual('42', reply['chat_id'])
                self.assertIn('usage status read back', reply['text'])
                self.assertNotIn('/codex_accounts reset', reply['text'])
                labels = [button.text for row in reply['reply_markup'].inline_keyboard for button in row]
                self.assertNotIn('Підтвердити', labels)
                self.assertEqual({}, command.pending)
                self.assertEqual(before, self.auth.read_bytes())

                await click(data)  # Replay of the same callback must not redeem again.
                self.assertTrue(answer.call_args.kwargs['show_alert'])
                self.assertEqual(2, send.await_count)

                stale = reply['reply_markup'].inline_keyboard[0][1].callback_data
                self.rows[0]['priority'], self.rows[1]['priority'] = 1, 0
                self.auth.write_text(json.dumps(self.store))
                reordered = self.auth.read_bytes()
                await click(stale)
                self.assertIn('Список змінився', answer.call_args.kwargs.get('text') or answer.call_args.args[0])
                self.assertEqual(reordered, self.auth.read_bytes())
                self.assertEqual([('GET', 'Bearer fake-token-two'), ('POST', 'Bearer fake-token-two'),
                                  ('GET', 'Bearer fake-token-two')], calls)

        asyncio.run(exercise())
