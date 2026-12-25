"""Isolated per-bot NapCat/OneBot v11 worker process."""

import asyncio
import os
import re
import signal
import sys
import threading

from bot import Bot, Store
from engine import Engine
from media import Vision
from onebot import OneBotBridge, OneBotSender, parse_onebot_message
from registry import Registry


class Binding:
    def __init__(self, registry, bot_id, bot):
        self.registry, self.bot_id, self.bot = registry, bot_id, bot

    def handle_event(self, event):
        ev_self = str(event.get("self_id") or "").strip()
        if self.bot.self_id and ev_self and ev_self != self.bot.self_id:
            print(f"ignoring event for mismatched QQ {ev_self} (expected {self.bot.self_id})")
            return
        post_type = event.get("post_type")
        if post_type == "meta_event":
            if not self.bot.self_id and ev_self:
                self.bot.self_id = ev_self
                self.registry.update_identity(self.bot_id, ev_self)
            return
        if post_type == "notice":
            if self.bot.owner:
                self.bot.handle_notice(event)
            return
        if post_type != "message":
            return

        if not self.bot.self_id and ev_self:
            self.bot.self_id = ev_self
            self.registry.update_identity(self.bot_id, ev_self)

        parsed = parse_onebot_message(
            event.get("message") if event.get("message") is not None else event.get("raw_message"),
            self_id=self.bot.self_id,
            bot_name=self.bot.name,
        )
        if parsed.text.startswith("绑定后台"):
            match = re.fullmatch(r"绑定后台\s*([a-fA-F0-9]{12})", parsed.text)
            if event.get("message_type") == "private" and match and not self.bot.owner:
                uid = str(event.get("user_id") or "")
                if uid and self.registry.claim(self.bot_id, match.group(1), uid):
                    self.bot.owner = uid
                    print("owner bound:", uid)
            return

        self.bot.receive(event)


async def run_async(folder, bot_id):
    os.umask(0o077)
    # Rely strictly on the allowlisted environment supplied by the manager process.
    registry = Registry(folder)
    entry = registry.get(bot_id)
    if not entry or not entry["active"]:
        return

    panel = registry.panel(bot_id)
    store = Store(panel.folder / "state.db")
    engine = Engine(entry["name"], registry.get_api_config)

    bridge_holder = {}

    async def verify_connection(probe):
        data = await probe("get_login_info", {}, timeout=10)
        if not isinstance(data, dict) or not data.get("user_id"):
            registry.status(bot_id, "账号校验失败，已断开")
            return False
        sid = str(data["user_id"]).strip()
        nick = str(data.get("nickname") or "").strip()
        expected = (bot.self_id or "").strip()
        if expected and sid != expected:
            print(f"QQ account mismatch: expected {expected}, got {sid}; rejecting connection")
            registry.status(bot_id, f"QQ 账号不匹配（期望 {expected}，实际 {sid}）")
            return False
        if not expected:
            bot.self_id = sid
            if nick and entry["name"] == bot_id:
                bot.name = nick
                engine.name = nick
                registry.update_identity(bot_id, sid, nick)
            else:
                registry.update_identity(bot_id, sid)
        return True

    async def on_connected():
        sender = bridge_holder["sender"]
        try:
            rooms = await sender.get_group_list()
            if rooms:
                panel.sync_rooms(rooms)
        except Exception as exc:
            print("get_group_list skipped:", type(exc).__name__)

    bridge = OneBotBridge(
        entry["mode"],
        entry["ws_url"],
        http_url=entry["http_url"],
        access_token=entry["access_token"],
        on_status=lambda st: registry.status(bot_id, st),
        on_connected=on_connected,
        verify_connection=verify_connection,
    )
    sender = OneBotSender(bridge, panel.folder / "stickers")
    bridge_holder["bridge"] = bridge
    bridge_holder["sender"] = sender

    bot = Bot(
        store,
        engine,
        sender,
        entry["owner"],
        entry["self_id"],
        {"*"},
        entry["name"],
    )
    bot.panel = panel
    bot.vision = Vision(sender.download, sender.lookup, engine.describe)

    binding = Binding(registry, bot_id, bot)
    bridge.on_event = binding.handle_event

    async def sync_loop():
        while True:
            await asyncio.sleep(600)
            try:
                store.prune()
            except Exception:
                pass
            try:
                rooms = await sender.get_group_list()
                if rooms:
                    panel.sync_rooms(rooms)
            except Exception:
                pass

    sync_task = asyncio.create_task(sync_loop())
    loop = asyncio.get_running_loop()

    # Exit automatically if the parent manager process terminates unexpectedly.
    if not sys.stdin.isatty():
        def _watch_parent():
            try:
                while sys.stdin.buffer.read(1):
                    pass
            except Exception:
                pass
            loop.call_soon_threadsafe(bridge.stop)

        threading.Thread(target=_watch_parent, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, bridge.stop)
        except NotImplementedError:
            pass
    try:
        await bridge.run()
    finally:
        sync_task.cancel()
        await engine.close()
        store.db.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_async(*sys.argv[1:]))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print("OneBot worker failed:", type(exc).__name__, exc)
        sys.exit(1)
