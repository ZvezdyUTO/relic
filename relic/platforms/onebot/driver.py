"""OneBot v11 / NapCat PlatformDriver implementation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from relic.domain.events import IncomingEvent
from relic.platforms.onebot.bridge import OneBotBridge
from relic.platforms.onebot.parser import onebot_event_to_incoming
from relic.platforms.onebot.sender import OneBotSender
from relic.storage.registry_repo import validate_http_url, validate_ws_url


class OneBotV11Driver:
    platform_id = "onebot_v11"
    display_name = "QQ · OneBot v11 / NapCat"
    supports_webui_login = True
    supports_webhook_ingress = False

    def validate_config(self, entry: dict[str, Any]) -> None:
        ws_url = entry.get("ws_url", "")
        http_url = entry.get("http_url", "")
        webui_url = entry.get("webui_url", "")
        if not validate_ws_url(ws_url):
            raise ValueError("NapCat WebSocket 地址需以 ws:// 或 wss:// 开头")
        if not validate_http_url(http_url):
            raise ValueError("OneBot HTTP 地址需以 http:// 或 https:// 开头")
        if not validate_http_url(webui_url):
            raise ValueError("NapCat WebUI 地址需以 http:// 或 https:// 开头")

    def parse_raw_event(
        self,
        raw_event: dict[str, Any],
        *,
        bound_self_id: str = "",
        bot_name: str = "机器人",
    ) -> IncomingEvent | None:
        return onebot_event_to_incoming(
            raw_event,
            bound_self_id=bound_self_id,
            bot_name=bot_name,
        )

    def create_runtime_transport(
        self,
        *,
        entry: dict[str, Any],
        stickers_dir: Path,
        on_raw_event: Callable[[dict[str, Any]], None],
        on_status: Callable[[str], None],
        on_connected: Callable[[], Any],
        verify_identity: Callable[[str], Any],
    ) -> tuple[OneBotBridge, OneBotSender]:
        async def _verify_probe(probe: Callable[..., Any]) -> bool:
            try:
                info = await probe("get_login_info", timeout=10)
            except Exception:
                on_status("登录校验失败，重试中")
                return False
            uid = str(info.get("user_id") or "") if isinstance(info, dict) else ""
            if not uid:
                on_status("未获取到 QQ 账号，重试中")
                return False
            return bool(await verify_identity(uid))

        bridge = OneBotBridge(
            entry["ws_url"],
            http_url=entry.get("http_url") or "",
            access_token=entry.get("access_token") or "",
            on_event=on_raw_event,
            on_status=on_status,
            on_connected=on_connected,
            verify_connection=_verify_probe,
        )
        sender = OneBotSender(bridge, stickers_dir)
        return bridge, sender

    async def probe_login_status(
        self,
        entry: dict[str, Any],
        *,
        runtime_connected: bool = False,
        webui_client: Any = None,
    ) -> dict[str, Any]:
        _ = runtime_connected
        if webui_client is None:
            raise ValueError("OneBot WebUI client not configured")
        return await webui_client.probe_status(
            webui_url=entry.get("webui_url", ""),
            webui_token=entry.get("webui_token", ""),
            http_url=entry.get("http_url", ""),
            access_token=entry.get("access_token", ""),
            cached_self_id=entry.get("self_id", ""),
        )

    async def refresh_login_qrcode(
        self,
        entry: dict[str, Any],
        *,
        webui_client: Any = None,
    ) -> dict[str, Any]:
        if webui_client is None:
            raise ValueError("OneBot WebUI client not configured")
        return await webui_client.refresh_qrcode(
            webui_url=entry.get("webui_url", ""),
            webui_token=entry.get("webui_token", ""),
            http_url=entry.get("http_url", ""),
            access_token=entry.get("access_token", ""),
            cached_self_id=entry.get("self_id", ""),
        )

    async def quick_login(
        self,
        entry: dict[str, Any],
        *,
        uin: str,
        bound_self_id: str = "",
        webui_client: Any = None,
    ) -> dict[str, Any]:
        if bound_self_id and uin and uin != bound_self_id:
            raise ValueError(f"该角色已绑定 QQ {bound_self_id}，不能快速登录其他账号")
        if webui_client is None:
            raise ValueError("OneBot WebUI client not configured")
        return await webui_client.quick_login(
            webui_url=entry.get("webui_url", ""),
            webui_token=entry.get("webui_token", ""),
            uin=uin,
        )

    async def fetch_offline_rooms(
        self,
        entry: dict[str, Any],
        *,
        expected_self_id: str = "",
        webui_client: Any = None,
    ) -> list[tuple[str, str]]:
        http_url = str(entry.get("http_url") or "").strip()
        if not http_url or webui_client is None:
            raise ConnectionError("尚未连接消息通道")
        return await webui_client.fetch_group_list(
            http_url=http_url,
            access_token=entry.get("access_token", ""),
            expected_self_id=expected_self_id,
        )
