import asyncio
import base64
import mimetypes
import re
import time
from urllib.parse import urlparse

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image
from astrbot.api.star import Context, Star


class MoeMeterPlugin(Star):
    """猫猫指数判定器插件。

    提供文字版 `/moedex <类型> <名字>` 和图像版 `/moedex_img <类型>` 指令。
    支持结果缓存、内容安全过滤以及基于多模态模型的图片识别。
    """

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self._cfg = config
        self.text_cache: dict = {}
        self.waiting_images: dict = {}
        logger.info("[MoeMeter] 猫猫指数判定器已就绪～")

    # ----------------- 文字指令 -----------------
    @filter.command("moedex")
    async def moedex_text(self, event: AstrMessageEvent):
        """处理 /moedex 文字指令。格式：/moedex <类型> <名字>"""
        msg = event.message_str.strip()
        parts = msg.split(" ", 2)
        if len(parts) < 3 or not parts[1] or not parts[2]:
            yield event.plain_result(
                "🌸 猫猫没看懂喵～ 正确用法是：/moedex <类型> <名字>\n"
                "例如：/moedex 可爱 noirtei"
            )
            return

        type_ = parts[1].strip()
        name = parts[2].strip()
        result = await self._do_text_power(event, type_, name)
        if result is not None:
            yield result

    # ----------------- 图像指令 -----------------
    @filter.command("moedex_img")
    async def moedex_img(self, event: AstrMessageEvent):
        """处理 /moedex_img 指令。格式：/moedex_img <类型>，随后发送图片。"""
        msg = event.message_str.strip()
        parts = msg.split(" ", 1)
        type_ = (
            parts[1].strip()
            if len(parts) > 1 and parts[1].strip()
            else self._cfg.default_type
        )

        session_id = event.session_id
        sender_id = event.get_sender_id()
        key = (session_id, sender_id)
        timeout = self._cfg.img_timeout

        if key in self.waiting_images:
            yield event.plain_result(
                "🌸 猫猫还在等上一张图片呢喵～ 先把图发出来再开新的鉴定吧 (。・ω・。)"
            )
            return

        yield event.plain_result(
            f"🌸 猫猫收到啦！请在 {timeout} 秒内发一张图片给我喵～ "
            f"让我来鉴定一下你的 {type_} 指数！(。・ω・。)"
        )

        img_event = asyncio.Event()
        self.waiting_images[key] = {
            "type_": type_,
            "event": img_event,
            "image_url": None,
        }

        try:
            await asyncio.wait_for(img_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self.waiting_images.pop(key, None)
            yield event.plain_result(
                "⏰ 唔…等了那么久都没有收到图片呢 (´；ω；`) 猫猫只好先下班啦～"
            )
            return

        if (info := self.waiting_images.pop(key, None)) is None:
            yield event.plain_result(
                "诶诶？猫猫想要的是图片啦，不是文字喵～ 请发一张图片给我～"
            )
            return

        image_url: str | None = info.get("image_url")  # type: ignore[assignment]
        if not image_url:
            yield event.plain_result(
                "诶诶？猫猫想要的是图片啦，不是文字喵～ 请发一张图片给我～"
            )
            return

        type_: str = info["type_"]  # type: ignore[assignment]

        desc = await self._recognize_image(image_url, event)
        if desc is None:
            yield event.plain_result(
                "😿 猫猫看不清这张图片喵… 请换一张清晰的图片再试～"
            )
            return

        ok, result = await self._judge_by_desc(type_, desc, event)
        if not ok:
            yield event.plain_result(result)
            return
        yield event.plain_result(
            f"🌸 {type_} 指数鉴定完毕喵！\n\n"
            f"经过猫猫的认真观察，图中主体的 {type_} 指数高达 {result}！✨"
        )

    # ----------------- 全局消息监听（高优先级截获图片） -----------------
    @filter.event_message_type(filter.EventMessageType.ALL, priority=200)
    async def on_all_message(self, event: AstrMessageEvent):
        """高优先级监听所有消息，捕获等待中的图片并设置事件。"""
        session_id = event.session_id
        sender_id = event.get_sender_id()
        key = (session_id, sender_id)

        info = self.waiting_images.get(key)
        if not isinstance(info, dict):
            return

        for seg in event.message_obj.message:
            if isinstance(seg, Image):
                info["image_url"] = seg.url
                info["event"].set()
                # 阻断消息继续传播
                try:
                    event.stop_event()
                except AttributeError:
                    pass
                return

    # ----------------- 文字版核心逻辑 -----------------
    async def _do_text_power(self, event: AstrMessageEvent, type_: str, name: str):
        """执行文字版指数判定（含安全过滤和缓存），返回消息事件结果。"""
        cache_key = f"{type_.lower()}_{name.lower()}"
        cache_ttl = self._cfg.cache_ttl * 60

        # 缓存命中直接返回（条目来自已通过安全审核的结果，无需再调 LLM 审核）
        if cache_ttl > 0 and cache_key in self.text_cache:
            entry = self.text_cache[cache_key]
            if time.time() < entry["expire_at"]:
                score, comment = entry["score"], entry["comment"]
                hint = " 📋 缓存结果" if self._cfg.show_cache_hint else ""
                return event.plain_result(
                    f"🌸 诶？这个问题猫猫刚刚回答过啦！{name} 的 {type_} 指数还是 {score}% 喵～ {comment}{hint}"
                )
            del self.text_cache[cache_key]

        safe, error_msg = await self._check_content_safety(type_, name, event)
        if not safe:
            return event.plain_result(error_msg)

        provider_id = await self._get_provider(event, "power_model")

        system_prompt = (
            "你是一个指数判定器，可以根据名字给出各种有趣的指数分数（0-100%）和简短的幽默评语（25字以内）。"
            "输出格式固定为：数字加百分号，一个竖线，再评语，例如 90%|超可爱。不要额外解释。"
        )
        user_prompt = f"请判定 {name} 的 {type_} 指数。"

        temp = self._cfg.temperature
        try:
            llm_resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=user_prompt,
                system_prompt=system_prompt,
                temperature=temp,
            )
            raw = llm_resp.completion_text.strip()
        except Exception as e:
            logger.error(f"[MoeMeter] 文字判定失败：{e}")
            return event.plain_result("😿 猫猫暂时没法判定喵… 请稍后再试～")

        score, comment = self._parse_response(raw)
        output = f"🌸 鉴定完毕喵！经过猫猫掐爪一算，{name} 的 {type_} 指数为 {score}%！{comment} ✨"

        if cache_ttl > 0:
            self.text_cache[cache_key] = {
                "score": score,
                "comment": comment,
                "expire_at": time.time() + cache_ttl,
            }
        return event.plain_result(output)

    # ----------------- 图像识别与判定 -----------------
    @staticmethod
    def _to_model_image_url(url: str) -> str:
        """将平台返回的图片 URL 转为可被多模态模型消费的形式。

        - http(s) 直接透传
        - file:// 或本地路径读取文件转为 base64 data URL
        """
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https"):
            return url
        if parsed.scheme == "file":
            path = parsed.path
        else:
            path = url
        try:
            with open(path, "rb") as f:
                data = base64.b64encode(f.read()).decode("ascii")
            mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
            return f"data:{mime};base64,{data}"
        except (OSError, ValueError):
            return url

    async def _recognize_image(
        self, image_url: str, event: AstrMessageEvent
    ) -> str | None:
        """调用多模态模型识别图片内容，返回简短描述。"""
        provider_id = await self._get_provider(event, "vision_model")
        model_url = self._to_model_image_url(image_url)
        try:
            llm_resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt="请用一句话描述这张图片的内容，尽量简洁客观，25字以内。若图片涉及政治、暴力、色情或不适宜内容，请只回复：无法识别。",
                image_urls=[model_url],
            )
            desc = llm_resp.completion_text.strip()
            logger.debug(f"[MoeMeter] 图片识别结果：{desc}")
            return desc
        except Exception as e:
            logger.error(f"[MoeMeter] 图片识别失败：{e}")
            return None

    async def _judge_by_desc(
        self, type_: str, desc: str, event: AstrMessageEvent
    ) -> tuple[bool, str]:
        """根据图片描述文本，生成指数分数和评语。

        Returns:
            (success, text): success 为 True 时 text 是 `分数%！评语`，失败时为独立错误提示。
        """
        safe, _ = await self._check_content_safety(type_, desc, event)
        if not safe:
            return False, "🐱 输入内容未通过安全审核，无法判定喵…"
        provider_id = await self._get_provider(event, "power_model")

        system_prompt = (
            "你是一个指数判定器，可以根据描述给出有趣的指数分数（0-100%）和简短的幽默评语（25字以内）。"
            "输出格式固定为：数字加百分号，一个竖线，再评语，例如 90%|超可爱。不要额外解释。"
        )
        user_prompt = f"以下描述来自 AI 对一张图片的识别结果，请根据这段描述判定 {type_} 指数：\n{desc}"

        temp = self._cfg.temperature
        try:
            llm_resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=user_prompt,
                system_prompt=system_prompt,
                temperature=temp,
            )
            raw = llm_resp.completion_text.strip()
        except Exception as e:
            logger.error(f"[MoeMeter] 判定失败：{e}")
            return False, "😿 猫猫判定失败了呢… 请稍后再试～"

        score, comment = self._parse_response(raw)
        return True, f"{score}%！{comment}"

    # ----------------- 内容安全过滤 -----------------
    async def _check_content_safety(
        self, type_: str, name: str, event: AstrMessageEvent
    ) -> tuple[bool, str]:
        """调用 LLM 审核输入内容是否合法。

        Returns:
            (allowed, error_message): allowed 为 True 表示通过审核。
            如果审核失败（LLM 异常），返回 (False, 错误提示消息)。
            如果内容被拒绝，返回 (False, 拒绝提示消息)。
        """
        provider_id = await self._get_provider(event, "power_model")

        system_prompt = (
            "你是一个内容安全审核员。审查以下指数判定的输入，确保没有任何政治、暴力或公众人物的内容。"
            "只允许普通词汇、虚构角色、自然事物、抽象概念和动植物等。"
            "只输出 ALLOW 或 DENY，不要额外解释。"
        )
        user_prompt = f"指数类型：{type_}\n待审查内容：{name}"

        try:
            llm_resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=user_prompt,
                system_prompt=system_prompt,
                temperature=0.0,
            )
            result = llm_resp.completion_text.strip().upper()
        except Exception as e:
            logger.error(f"[MoeMeter] 内容审核失败：{e}")
            return False, "😿 猫猫暂时没法进行安全检查喵… 请稍后再试～"

        if "DENY" in result or "NOT ALLOW" in result:
            logger.info(f"[MoeMeter] 内容审核不通过：type={type_}, name={name}")
            return (
                False,
                "🚫 喵！猫猫检测到输入内容涉及不适当的信息，无法进行判定。请换个对象再试试～",
            )
        if "ALLOW" in result:
            return True, ""
        logger.warning(f"[MoeMeter] 内容审核返回异常：{result}")
        return False, "😿 猫猫暂时没法进行安全检查喵… 请稍后再试～"

    # ----------------- 辅助方法 -----------------
    async def _get_provider(self, event: AstrMessageEvent, config_key: str) -> str:
        """Get the configured LLM provider ID, falling back to the session default."""
        specific: str = str(getattr(self._cfg, config_key, "")).strip()
        if specific:
            return specific
        umo = event.unified_msg_origin
        return await self.context.get_current_chat_provider_id(umo=umo)

    @staticmethod
    def _parse_response(raw: str) -> tuple[str, str]:
        """解析 LLM 输出，期望格式为 `<分数>%|<评语>`。失败则返回原字符串和默认评语。

        分数支持 0-100 的整数或小数（如 `0.1%`、`9.9%`），会被截断到 0-100。
        """
        if "|" in raw:
            parts = raw.split("|", 1)
            match = re.search(r"\d{1,3}(?:\.\d+)?", parts[0])
            if match:
                score = max(0.0, min(100.0, float(match.group(0))))
                return f"{score:g}", parts[1].strip()
        return raw, "暂无评语喵～"
