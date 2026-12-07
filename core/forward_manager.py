# 转发管理
from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger
from typing import Any, Dict, List, Optional


# 合并转发最多嵌套层数（含最外层）。SnowLuma / NapCat 发送嵌套 node 时的上限都是 3 层。
MAX_FORWARD_DEPTH = 3
# 超出层数或无法展开时用的占位文本
NESTED_PLACEHOLDER = "[聊天记录]"


class ForwardRebuildError(Exception):
    """重建合并转发失败（由调用方回退到原样转发）。"""


class ForwardManager:
    def __init__(self, event: AstrMessageEvent):
        self.event = event

    async def get_forward_msg(self):
        """获取转发消息

        Returns:
            Dict: 转发消息
        """
        client = self.event.bot
        payloads = {"message_id": self.event.message_obj.message_id}
        response = await client.api.call_action("get_forward_msg", **payloads)
        return response

    async def send_forward_msg_raw(self, message_id: int, group_id: int):
        """原样转发单条消息（OneBot 扩展 API forward_group_single_msg）

        注意: 对于套了多层的聊天记录, 部分 OneBot 实现只会带上内层聊天记录的原始 res_id,
        换群之后内层点不开。聊天记录请使用 send_forward_msg_smart。

        Args:
            group_id (int): 群号
        """
        client = self.event.bot
        payloads = {"group_id": group_id, "message_id": message_id}
        await client.api.call_action("forward_group_single_msg", **payloads)

    async def send_forward_msg_smart(
        self, message_id: int, group_id: int, message: Optional[List] = None
    ) -> str:
        """转发一条消息。聊天记录（合并转发）会被逐层展开后重新构造, 保证每一层都能在目标群打开;
        重建失败或不是聊天记录时回退到原样转发。

        Args:
            message_id (int): 源消息 ID
            group_id (int): 目标群号
            message (List, optional): 已通过 get_msg 取到的消息段, 省略时会自动获取

        Returns:
            str: "rebuild" 表示重建发送, "raw" 表示原样转发
        """
        try:
            if message is None:
                detail = await self.event.bot.api.call_action(
                    "get_msg", message_id=int(message_id)
                )
                message = (detail or {}).get("message") or []
            if self._has_forward(message):
                nodes = await self.build_nodes_from_segments(message)
                await self.event.bot.api.call_action(
                    "send_group_forward_msg", group_id=int(group_id), messages=nodes
                )
                return "rebuild"
        except Exception as e:
            logger.warning(
                f"[SowingDiscord] 重建聊天记录失败, 回退为原样转发 (消息 ID: {message_id}): {e!r}"
            )
        await self.send_forward_msg_raw(message_id, group_id)
        return "raw"

    # ---------- 聊天记录重建 ----------

    @staticmethod
    def _has_forward(message: Any) -> bool:
        return isinstance(message, list) and any(
            isinstance(seg, dict) and seg.get("type") == "forward" for seg in message
        )

    async def build_nodes_from_segments(self, message: List) -> List[Dict]:
        """把源消息（只含一个 forward 段的聊天记录）展开成可直接发送的顶层 node 列表。"""
        forwards = [
            seg for seg in message if isinstance(seg, dict) and seg.get("type") == "forward"
        ]
        if len(forwards) != 1:
            raise ForwardRebuildError(f"消息中有 {len(forwards)} 个聊天记录段, 无法重建")
        nodes = await self._expand_forward(forwards[0].get("data") or {}, depth=0)
        if not nodes:
            raise ForwardRebuildError("聊天记录内容为空")
        return nodes

    async def _fetch_forward_messages(self, data: Dict) -> List[Dict]:
        """取得一个 forward 段里的所有消息。优先用段内自带的 content, 否则调用 get_forward_msg。"""
        inline = data.get("content")
        if isinstance(inline, list) and inline:
            return inline

        forward_id = str(data.get("id") or data.get("res_id") or data.get("resid") or "").strip()
        if not forward_id:
            raise ForwardRebuildError("聊天记录缺少 id")

        resp = await self.event.bot.api.call_action("get_forward_msg", id=forward_id)
        if isinstance(resp, dict):
            msgs = resp.get("messages")
            if msgs is None:
                msgs = resp.get("message")
            if msgs is None and isinstance(resp.get("data"), dict):
                msgs = resp["data"].get("messages")
        else:
            msgs = resp
        if not isinstance(msgs, list):
            raise ForwardRebuildError(f"get_forward_msg 返回格式无法识别: {type(resp).__name__}")
        return msgs

    async def _expand_forward(self, data: Dict, depth: int) -> List[Dict]:
        """把一个 forward 段展开为 node 列表, 内层聊天记录递归展开为嵌套 node。"""
        messages = await self._fetch_forward_messages(data)
        nodes: List[Dict] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            # 已经是 node 段（部分实现的 content 字段）则取其 data
            if msg.get("type") == "node" and isinstance(msg.get("data"), dict):
                msg = msg["data"]
            node = await self._build_node(msg, depth)
            if node is not None:
                nodes.append(node)
        return nodes

    async def _build_node(self, msg: Dict, depth: int) -> Optional[Dict]:
        sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
        user_id = msg.get("user_id") or sender.get("user_id") or msg.get("uin") or 0
        nickname = (
            sender.get("card")
            or sender.get("nickname")
            or msg.get("nickname")
            or msg.get("name")
            or str(user_id)
        )
        segments = msg.get("message")
        if segments is None:
            segments = msg.get("content")
        if isinstance(segments, str):
            segments = [{"type": "text", "data": {"text": segments}}] if segments else []
        if not isinstance(segments, list):
            return None

        content = await self._convert_segments(segments, depth)
        if not content:
            return None

        node_data: Dict[str, Any] = {
            "user_id": str(user_id),
            "uin": str(user_id),
            "nickname": str(nickname),
            "name": str(nickname),
            "content": content,
        }
        t = msg.get("time")
        if isinstance(t, int) and 0 < t < 0xFFFFFFFF:
            node_data["time"] = t
        # 注意: 不能带 message_id / id, 否则 OneBot 实现会把节点当成“引用已有消息”。
        return {"type": "node", "data": node_data}

    async def _convert_segments(self, segments: List, depth: int) -> List[Dict]:
        """清洗单条消息的消息段; 若这条消息本身是一个聊天记录, 返回嵌套的 node 列表。"""
        meaningful = [s for s in segments if isinstance(s, dict) and s.get("type") != "reply"]
        forwards = [s for s in meaningful if s.get("type") == "forward"]

        # 整条消息就是一个聊天记录 -> 嵌套 node（content 为 node 列表即是嵌套转发）
        if len(forwards) == 1 and len(meaningful) == 1:
            if depth + 1 < MAX_FORWARD_DEPTH:
                try:
                    inner = await self._expand_forward(forwards[0].get("data") or {}, depth + 1)
                    if inner:
                        return inner
                except Exception as e:
                    logger.warning(f"[SowingDiscord] 展开第 {depth + 2} 层聊天记录失败: {e!r}")
            return [{"type": "text", "data": {"text": NESTED_PLACEHOLDER}}]

        out: List[Dict] = []
        for seg in meaningful:
            stype = seg.get("type")
            data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if stype == "forward":
                # 与其他内容混在一起的聊天记录无法嵌套, 用占位文本代替失效的卡片
                out.append({"type": "text", "data": {"text": NESTED_PLACEHOLDER}})
                continue
            if stype == "at":
                name = data.get("name") or data.get("qq") or ""
                out.append({"type": "text", "data": {"text": f"@{name} "}})
                continue
            if stype == "text" and not str(data.get("text", "")):
                continue
            # 只保留标量字段（OneBot 实现拒收嵌套对象, 例如 reply 段带的 message 数组）
            clean = {
                k: v
                for k, v in data.items()
                if v is not None and isinstance(v, (str, int, float, bool))
            }
            out.append({"type": stype, "data": clean})
        return out
