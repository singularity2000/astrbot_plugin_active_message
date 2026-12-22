"""Offline integration tests with AstrBot 4.30 and a temporary SQLite store."""
import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from astrbot.core.agent.message import dump_messages, load_messages
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI
from astrbot_plugin_active_message.active_message.history import DeliveryHistory
from astrbot_plugin_active_message.active_message.proactive import persist_proactive_message


class HistoryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "index.json"
        self.db = SQLiteDatabase(str(root / "test.db"))
        self.addAsyncCleanup(self.db.engine.dispose)
        await self.db.initialize()
        self.initial = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
        await self.db.create_conversation("sid", "test", content=self.initial, cid="cid")

        async def get(sid, cid):
            row = await self.db.get_conversation_by_id(cid)
            return SimpleNamespace(cid=cid, history=json.dumps(row.content))

        async def update(sid, cid, history):
            await self.db.update_conversation(cid, content=history)

        self.manager = SimpleNamespace(db=self.db, get_conversation=get, update_conversation=update)
        self.log = Mock()
        self.plugin = SimpleNamespace(
            PLUGIN_ID="test", context=SimpleNamespace(conversation_manager=self.manager),
            observer=self.log, delivery_history=DeliveryHistory(self.path, self.manager, self.log),
            _now=lambda sid: datetime.fromisoformat("2026-12-23T08:30:00+08:00"),
        )
        self.meta = dict(plugin="test", trigger_type="主动聊天", history_conversation_id="cid", run_id="first")
        self.event = SimpleNamespace(unified_msg_origin="sid", get_extra=lambda *_: self.meta)

    async def send(self, key, content):
        await persist_proactive_message(self.plugin, self.event, key, content)

    async def request(self):
        conv = await self.manager.get_conversation("sid", "cid")
        return SimpleNamespace(conversation=conv, contexts=json.loads(conv.history))

    async def test_round_trip_and_grouping(self):
        await self.send("a", "morning")
        await self.send("a", "morning")
        await self.send("b", [{"type": "image"}])
        self.meta = dict(plugin="test", trigger_type="主动聊天", history_conversation_id="cid", run_id="next")
        await self.send("c", "morning")
        self.log.error.assert_not_called()
        req = await self.request()
        self.assertEqual(len(req.contexts), 5)
        self.assertNotIn("morning", self.path.read_text(encoding="utf-8"))
        index = DeliveryHistory(self.path, self.manager, self.log)
        await index.project(req)
        await index.project(req)
        self.assertEqual(len(req.contexts), 7)
        self.assertIn("08:30:00+08:00 周三", req.contexts[2]["content"][0]["text"])
        messages = load_messages(req.contexts)
        self.assertTrue(messages[2]._no_save and messages[5]._no_save)
        provider = object.__new__(ProviderGoogleGenAI)
        out = await provider._prepare_conversation({"model": "gemini-3.8-flash",
                                                     "messages": dump_messages(messages)})
        self.assertEqual([c.role for c in out], ["user", "model"] * 3)
        self.assertEqual([p.text for p in out[3].parts], ["morning", "[Image]"])
        await self.db.update_conversation("cid", content=dump_messages(messages, include_temporary=True))
        self.assertEqual((await self.request()).contexts, json.loads(req.conversation.history))

    async def test_skip_and_changed_history(self):
        await self.send("a", [])
        self.meta["trigger_type"] = "智能插话"
        await self.send("b", "ignored")
        self.assertFalse(self.path.exists())
        self.meta["trigger_type"] = "主动聊天"
        await self.send("c", "morning")
        req = await self.request()
        req.contexts.pop(0)
        await self.plugin.delivery_history.project(req)
        self.assertEqual(len(req.contexts), 2)

    async def test_broken_index_does_not_resend_or_overwrite(self):
        self.path.write_text("{", encoding="utf-8")
        await self.send("a", "delivered")
        await self.send("a", "delivered")
        req = await self.request()
        await self.plugin.delivery_history.project(req)
        self.assertEqual(len(req.contexts), 3)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{")
        self.assertTrue(self.log.error.called)

    async def test_first_message_and_new_identity(self):
        await self.db.update_conversation("cid", content=[])
        await self.send("a", "hello again")
        req = await self.request()
        await self.plugin.delivery_history.project(req)
        await self.plugin.delivery_history.project(req)
        self.assertEqual([m["role"] for m in req.contexts], ["user", "assistant"])
        # Same content in a new branch is not evidence of proactive delivery.
        await self.db.update_conversation("cid", content=[])
        await self.db.update_conversation("cid", content=json.loads(req.conversation.history))
        fresh = await self.request()
        await self.plugin.delivery_history.project(fresh)
        self.assertEqual(len(fresh.contexts), 1)

    async def test_large_history_and_persona_prefix(self):
        base = self.initial * 400
        await self.db.update_conversation("cid", content=base)
        await self.send("a", "hello again")
        req = await self.request()
        req.contexts.insert(0, {"role": "user", "content": "persona"})
        await self.plugin.delivery_history.project(req)
        self.assertEqual(req.contexts[1:801], base)
        self.assertTrue(req.contexts[-2]["_no_save"])
        self.assertEqual(req.contexts[-1]["content"][0]["text"], "hello again")
