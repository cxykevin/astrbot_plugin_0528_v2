"""AstrBot 4.30 原生 Agent Runtime：把 alkaid0 接成官方 ``AgentRuntime``。

4.30 起内核提供了 ``context.agent.register_runtime()`` 与 ``AgentRuntime`` /
``AgentSession`` 协议，第三方执行器不再需要 monkey patch 内核的第三方子阶段。
本模块只做三件事：

1. ``Alkaid0Runtime.open_session()``：按 ``umo`` 维护 :class:`Alkaid0Session`；
2. ``Alkaid0Session.execute_turn()``：把一轮输入攒批（中间 turn 空回、最后一个
   turn 合并发送），再把 ACP 的 ``session/update`` 翻译成内核标准事件；
3. ``native_render=False`` 时复用旧 ``Alkaid0Runner`` 的发送逻辑，保留表情包 /
   CQ / at 这些内核 ``present_turn`` 表达不了的能力。

事件流交给内核 ``present_turn`` 渲染：正文走 ``TextDelta``，工具调用走
``ToolStarted`` / ``ToolFinished``，最终结果放在 ``TurnResult.content``。
"""

from __future__ import annotations

import asyncio
import json
import time
import typing as T
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from astrbot.api import logger

try:  # AstrBot >= 4.30
    from astrbot.core.agent.events import (
        MessageCompleted,
        RuntimeErrorInfo,
        TextDelta,
        ToolFinished,
        ToolStarted,
        TurnStatus,
    )
    from astrbot.core.agent.output import ExtensionOutput, PlainOutput
    from astrbot.core.agent.runtime import (
        AgentInput,
        AgentRuntime,
        AgentSession,
        AgentTurn,
        TurnResult,
    )

    HAS_NATIVE_RUNTIME = True
except ImportError:  # AstrBot < 4.30：模块仍可导入，注册时由 main 跳过
    HAS_NATIVE_RUNTIME = False

    class _Payload:
        def __init__(self, **kwargs: T.Any) -> None:
            self.__dict__.update(kwargs)

    RuntimeErrorInfo = TextDelta = ToolFinished = ToolStarted = _Payload  # type: ignore[misc,assignment]
    MessageCompleted = ExtensionOutput = _Payload  # type: ignore[misc,assignment]
    PlainOutput = _Payload  # type: ignore[misc,assignment]

    class TurnStatus(str, Enum):  # type: ignore[no-redef]
        COMPLETED = "completed"
        CANCELLED = "cancelled"
        FAILED = "failed"

    class TurnResult(_Payload):  # type: ignore[no-redef]
        def __init__(
            self,
            status: T.Any = None,
            content: tuple = (),
            error: T.Any = None,
            reason: str = "completed",
        ) -> None:
            self.status = status
            self.content = content
            self.error = error
            self.reason = reason

    class AgentRuntime:  # type: ignore[no-redef]
        pass

    class AgentSession:  # type: ignore[no-redef]
        runtime_name = "alkaid0"

        def __init__(
            self, session_id: str, umo: str, *, runtime_name: str = "alkaid0"
        ) -> None:
            self.id = session_id
            self.umo = umo
            self.runtime_name = runtime_name
            self.active_turn = None
            self._turns: set = set()
            self._closed = False

        @property
        def closed(self) -> bool:
            return self._closed

        @property
        def pending_turn_count(self) -> int:
            return 0

        async def close(self) -> None:
            self._closed = True

    class AgentTurn:  # type: ignore[no-redef]
        pass

    AgentInput = T.Any  # type: ignore[misc,assignment]

from astrbot.api.message_components import Image, Plain

from . import agent_runner as runner_mod
from . import at_parse, cq_parse, meme_bridge, quote_message
from .acp import ACPConnectionError, ACPError, GroupSession, SessionPool
from .acp import approval as approval_mod
from .acp import protocol as acp
from .turn_queue import (
    ACTION_MERGED,
    ACTION_RUN,
    TurnQueue,
    TurnSlot,
    merge_prompt,
    strip_leading_slash,
)

LOG_PREFIX = "0528v2"

#: 原生 runtime 名称（写进 ``agent.runtime``）。
RUNNER_TYPE = runner_mod.RUNNER_TYPE


@dataclass
class _PendingInput:
    """一条等待合并的消息（中间 turn 空回时暂存）。"""

    label: str
    text: str
    sender_id: str = ""
    image_refs: tuple[str, ...] = ()
    message_id: str = ""
    event: T.Any = None


class Alkaid0Runtime(AgentRuntime):
    """alchemy：一个插件实例对应一个 runtime，会话按 ``umo`` 复用。"""

    def __init__(
        self,
        pool: SessionPool,
        plugin_config: Mapping | None = None,
        *,
        context: T.Any = None,
        settings_provider: T.Callable[[], Mapping] | None = None,
    ) -> None:
        self._pool = pool
        self._plugin_config = dict(plugin_config or {})
        self._context = context
        self._settings_provider = settings_provider or runner_mod.read_provider_settings
        self._sessions: dict[str, Alkaid0Session] = {}

    async def open_session(
        self,
        umo: str,
        *,
        session_id: str | None = None,
        options: dict | None = None,
        input: AgentInput | None = None,
    ) -> AgentSession:
        """按 ``umo`` 取/建会话；``options.config`` 是面板里的执行器配置。"""
        session = self._sessions.get(umo)
        if session is None or session.closed:
            session = Alkaid0Session(
                self,
                session_id=session_id or umo,
                umo=umo,
            )
            self._sessions[umo] = session
        if isinstance(options, Mapping):
            config = options.get("config")
            if isinstance(config, Mapping):
                session.apply_config(config)
        return session

    async def close(self) -> None:
        """释放全部会话；底层连接仍归 :class:`SessionPool` 所有。"""
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            try:
                await session.close()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不阻塞卸载
                logger.warning("%s: 关闭 runtime 会话失败：%s", LOG_PREFIX, exc)


class Alkaid0Session(AgentSession):
    """一条 ACP 会话在内核 turn 模型里的适配器。"""

    def __init__(
        self,
        runtime: Alkaid0Runtime,
        *,
        session_id: str,
        umo: str,
    ) -> None:
        super().__init__(session_id, umo, runtime_name=RUNNER_TYPE)
        self._runtime = runtime
        self._config: dict = {}
        self._settings = runner_mod.RunnerSettings.from_config(
            None, runtime._plugin_config
        )
        #: 等待合并的输入（中间 turn 空回时暂存，最后一个 turn 取走）
        self._batch: list[_PendingInput] = []
        self._batch_lock = asyncio.Lock()
        self._remote: GroupSession | None = None
        #: 旧发送路径（native_render=False）复用同一个 Runner 的纯逻辑
        self._runner = runner_mod.Alkaid0Runner(
            runtime._pool,
            runtime._plugin_config,
            TurnQueue(),
            settings_provider=runtime._settings_provider,
            context=runtime._context,
        )
        self._runner._settings = self._settings

    # ── 配置 ─────────────────────────────────────────────
    def apply_config(self, config: Mapping) -> None:
        """同步面板配置到本会话与内部 Runner。"""
        self._config = dict(config)
        self._settings = runner_mod.RunnerSettings.from_config(
            self._config, self._runtime._plugin_config
        )
        self._runner._settings = self._settings
        self._runner._pool.set_idle_timeout(self._settings.idle_timeout_sec)

    # ── AgentSession 契约 ────────────────────────────────
    async def execute_turn(self, turn: AgentTurn) -> TurnResult:
        """执行一轮；中间那几条先空回，最后一条带着整批一起发。"""
        item = self._capture(turn)
        async with self._batch_lock:
            self._batch.append(item)
            has_more = self.pending_turn_count > 0
        if has_more:
            # 后面还有人排队：这一轮什么都不发，让位给最后一个 turn 合并发送。
            logger.debug(
                "%s: 群 %s 的插话先空回，等最后一条一起发",
                LOG_PREFIX,
                runner_mod.object_key(turn.input.event),
            )
            return TurnResult(status=TurnStatus.COMPLETED, reason="skipped")

        async with self._batch_lock:
            batch = self._batch
            self._batch = []
        if not batch:
            batch = [item]
        event = batch[-1].event or turn.input.event
        return await self._run_batch(turn, batch, event)

    async def cancel_turn(self, turn: AgentTurn) -> None:
        """内核取消一轮时，把 ``session/cancel`` 通知发给 alkaid0。"""
        await self._cancel_remote()

    async def request_stop_turn(self, turn: AgentTurn) -> bool:
        """``/astop`` / 事件停止：发 cancel 通知，让远端自己收尾。"""
        await self._cancel_remote()
        return True

    async def history(self) -> list[dict]:
        """ACP 会话历史由 alkaid0 管理，这里不暴露给内核。"""
        return []

    async def close(self) -> None:
        """停止本会话的 turn，但保留连接池里的连接与会话记录。"""
        await super().close()
        self._remote = None

    # ── 内部 ─────────────────────────────────────────────
    def _capture(self, turn: AgentTurn) -> _PendingInput:
        """从内核输入里提取一轮需要的文本 / 图片 / 发送者。"""
        event = turn.input.event
        text = ""
        images: list[str] = []
        saw_components = False
        content = getattr(turn.input, "content", None)
        if content:
            saw_components = True
            for part in content:
                kind = getattr(part, "type", "")
                if kind == "plain":
                    text += str(getattr(part, "text", "") or "")
                elif kind == "image":
                    source = getattr(part, "source", "")
                    if source:
                        images.append(str(source))
        else:
            # AstrBot 4.30 的 AgentInput 通常不带 content（None = 用消息事件），
            # 文本与图片都要自己从消息链里取。直接读 message_str 会丢图片，
            # 有些平台还会在 message_str 里留下 ``[图片]`` 占位符。
            message_obj = getattr(event, "message_obj", None)
            components = getattr(message_obj, "message", None) or []
            if components:
                saw_components = True
            for component in components:
                if isinstance(component, Image):
                    ref = component.path or component.url or component.file
                    if ref:
                        images.append(str(ref))
                elif isinstance(component, Plain):
                    text += str(component.text or "")
        if not text and not saw_components:
            text = str(getattr(event, "message_str", "") or "")
        text = strip_leading_slash(text)

        # 引用链：被引用消息的正文与图片也要带给 alkaid0（与旧发送路径同款处理）。
        key = runner_mod.object_key(event)
        try:
            quote_text, quote_images = quote_message.quote_context(
                event,
                was_sent=lambda mid: self._runner._pool.was_message_sent(key, mid),
            )
        except Exception as exc:  # noqa: BLE001 - 引用解析失败不该挡住正常消息
            logger.warning("%s: 群 %s 解析引用消息失败：%s", LOG_PREFIX, key, exc)
            quote_text, quote_images = "", ()
        if quote_text:
            text = f"{quote_text}\n\n{text}" if text else quote_text
            logger.info(
                "%s: 群 %s 带上了引用消息（%d 字、%d 张图）",
                LOG_PREFIX,
                key,
                len(quote_text),
                len(quote_images),
            )
        if quote_images:
            images = images + list(quote_images)

        return _PendingInput(
            label=runner_mod.speaker_name(event),
            text=text,
            sender_id=runner_mod.sender_id(event),
            image_refs=tuple(images[: acp.MAX_PROMPT_IMAGES]),
            message_id=runner_mod.quote_message.message_id_of(event),
            event=event,
        )

    async def _run_batch(
        self,
        turn: AgentTurn,
        batch: list[_PendingInput],
        event: T.Any,
    ) -> TurnResult:
        """把一批输入交给 alkaid0；``native_render`` 决定谁来发消息。"""
        slot = self._make_slot(batch)
        if self._settings.native_render:
            return await self._run_native(turn, slot, event)
        return await self._run_plugin_send(slot, event)

    def _make_slot(self, batch: list[_PendingInput]) -> TurnSlot:
        """构造 :class:`TurnSlot`（单条原话 / 多条攒批合并）。"""
        senders = tuple((item.label, item.sender_id) for item in batch)
        message_ids = tuple(item.message_id for item in batch if item.message_id)
        images: list[str] = []
        for item in batch:
            images.extend(item.image_refs)
        if len(batch) == 1:
            item = batch[0]
            return TurnSlot(
                action=ACTION_RUN,
                text=item.text,
                speakers=(item.label,) if item.label else (),
                senders=senders,
                image_refs=tuple(images[: acp.MAX_PROMPT_IMAGES]),
                message_ids=message_ids,
            )
        merged = merge_prompt(batch)  # type: ignore[arg-type]
        return TurnSlot(
            action=ACTION_MERGED,
            text=merged,
            speakers=tuple(item.label for item in batch if item.label),
            senders=senders,
            image_refs=tuple(images[: acp.MAX_PROMPT_IMAGES]),
            message_ids=message_ids,
        )

    async def _acquire(self, event: T.Any) -> GroupSession:
        """取本群的 ACP 连接（复用连接池 / 工作目录绑定）。"""
        key = runner_mod.object_key(event)
        cwd = self._runner._cwd_for(key, event)
        session = await self._runner._pool.acquire(
            key,
            url=self._settings.url,
            cwd=cwd,
            cwd_root=runner_mod.workspace_root(self._settings.workspace_template),
        )
        session.client.set_permission_handler(
            runner_mod.build_permission_handler(
                session,
                label=key,
                settings_provider=lambda: self._settings,
            )
        )
        self._remote = session
        return session

    async def _cancel_remote(self) -> None:
        """把取消通知发给 alkaid0（不清理挂起的审批，等下一轮统一清）。"""
        session = self._remote
        if session is None or not session.session_id:
            return
        try:
            await session.client.session_cancel(session.session_id)
        except Exception as exc:  # noqa: BLE001 - 取消失败只记日志
            logger.warning(
                "%s: 群 %s 发送 session/cancel 失败：%s",
                LOG_PREFIX,
                session.key,
                exc,
            )

    # ── 原生渲染路径 ─────────────────────────────────────
    async def _run_native(
        self,
        turn: AgentTurn,
        slot: TurnSlot,
        event: T.Any,
    ) -> TurnResult:
        """消费 ACP 通知并翻译成内核事件，由 ``present_turn`` 统一发送。"""
        settings = self._settings
        #: 表情包：正文流式发文本时把 ``&&分类键&&`` 挡掉，收尾时交给表情包管理器
        #: 取图并主动发一次（native 渲染下内核不会替我们发图）。
        meme = meme_bridge.bridge_for(self._runtime._context, event)
        #: CQ / at 解析：native 路径也能走组件 —— 正文照常流式发文本，
        #: CQ 码 / @ 在流里被过滤器压住，收尾时把组件放进 ``MessageCompleted``，
        #: 由内核 ``chain_from_content`` 还原成 At / Face / Poke 等再发送。
        cq_dialect = cq_parse.platform_kind(event)
        cq_filter = (
            cq_parse.CqFilter(
                components=bool(cq_dialect),
                dialect=cq_dialect or cq_parse.DIALECT_ONEBOT,
            )
            if settings.cq_parse_enable
            else None
        )
        at_filter = (
            at_parse.AtFilter()
            if settings.at_parse_enable and at_parse.supported(event)
            else None
        )
        visible_parts: list[str] = []
        pending_components: list[T.Any] = []
        last_text_id = "msg_0"

        def _extension_of(component: T.Any) -> T.Any:
            return ExtensionOutput(
                namespace="astrbot.platform",
                name=str(getattr(component.type, "value", component.type)),
                value=json.loads(component.json()),
            )

        def _emit_parts(parts: list[tuple[str, T.Any]], message_id: str) -> None:
            nonlocal last_text_id
            for kind, value in parts:
                if kind == "text":
                    if value:
                        visible_parts.append(value)
                        self._emit_text(turn, message_id, value)
                        last_text_id = message_id
                elif kind == "at":
                    chain = runner_mod.MessageChain()
                    chain.at("", value)
                    if chain.chain:
                        pending_components.append(_extension_of(chain.chain[0]))
                elif kind == "component" and value is not None:
                    pending_components.append(_extension_of(value))

        def _emit_visible(raw: str, message_id: str) -> None:
            if not raw:
                return
            # 表情包标记先挡掉：群里只看到正文，``&&分类键&&`` 留给收尾取图。
            if meme is not None:
                original = raw
                raw = meme.filter_delta(raw)
                if raw != original:
                    logger.debug(
                        "%s: 表情包标记已挡：%r -> %r", LOG_PREFIX, original, raw
                    )
                if not raw:
                    return
            cq_parts = (
                cq_filter.feed(raw)
                if cq_filter is not None
                else [("text", raw)]
            )
            parts: list[tuple[str, T.Any]] = []
            for kind, value in cq_parts:
                if kind == "text" and at_filter is not None:
                    parts.extend(at_filter.feed(value))
                else:
                    parts.append((kind, value))
            _emit_parts(parts, message_id)

        prompt_text = await self._runner._decorated_prompt(slot, event)
        prompt_text, prompt_grant = approval_mod.extract_prompt_grant(
            prompt_text,
            enabled=settings.auto_approve_enable and settings.auto_approve_prompt,
        )

        images = await runner_mod.resolve_prompt_images(slot.image_refs)
        image_error = ""
        if slot.image_refs and not images:
            image_error = "图片读取失败"
            if prompt_text:
                prompt_text = f"{prompt_text}\n（图片读取失败，已忽略）"
        if not prompt_text and not images:
            if image_error:
                return TurnResult(
                    status=TurnStatus.FAILED,
                    error=RuntimeErrorInfo(code="image_error", message=image_error),
                    reason="error",
                )
            prompt_text = "继续"

        try:
            session = await self._acquire(event)
        except Exception as exc:  # noqa: BLE001 - 连接问题上报给内核
            return TurnResult(
                status=TurnStatus.FAILED,
                error=RuntimeErrorInfo(
                    code="connect_failed", message=f"连接 Alkaid0 失败：{exc}"
                ),
                reason="error",
            )

        if images and not session.supports_prompt_images:
            images = []
            note = "（当前 Alkaid0 服务端不支持图片输入（未声明 v0.7 能力），图片已忽略）"
            prompt_text = f"{prompt_text}\n{note}" if prompt_text else note

        session.set_prompt_grant(prompt_grant)
        queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()

        def _on_notification(method: str, params: dict) -> None:
            queue.put_nowait((method, params))

        unsubscribe = session.client.subscribe(_on_notification)
        transcript = runner_mod._TurnTranscript()
        stop_reason = ""
        error_msg = ""
        deadline = time.monotonic() + settings.turn_timeout_sec
        approval_seen: set[int] = set()
        approval_generic = False
        approval_seq = int(getattr(session, "approval_seq", 0))

        try:
            async with session.lock:
                clear_deferred = getattr(session.client, "clear_deferred", None)
                if callable(clear_deferred):
                    clear_deferred()
                await session.client.session_prompt(
                    session.session_id,
                    prompt_text,
                    images=images,
                    timeout=settings.turn_timeout_sec,
                )
                if slot.message_ids:
                    self._runner._pool.remember_sent(session.key, slot.message_ids)

                while True:
                    if not session.client.connected:
                        raise ACPConnectionError(
                            f"群 {session.key}：ACP 连接已断开，本轮中断"
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ACPError(
                            f"等待 Alkaid0 响应超时（{settings.turn_timeout_sec:g}s）"
                        )
                    try:
                        _method, params = await asyncio.wait_for(
                            queue.get(), timeout=min(1.0, remaining)
                        )
                    except TimeoutError:
                        continue

                    update = params.get("update")
                    if not isinstance(update, dict):
                        continue
                    kind = update.get("sessionUpdate", "")

                    if kind in (
                        acp.UPDATE_AGENT_MESSAGE_CHUNK,
                        acp.UPDATE_AGENT_MESSAGE,
                    ):
                        text = acp.extract_text(update.get("content"))
                        if not text:
                            continue
                        message_id = str(update.get("messageId") or "msg_0")
                        transcript.add_text(
                            message_id,
                            text,
                            replace=(kind == acp.UPDATE_AGENT_MESSAGE),
                        )
                        if kind == acp.UPDATE_AGENT_MESSAGE_CHUNK:
                            _emit_visible(text, message_id)
                    elif kind in (
                        acp.UPDATE_AGENT_THOUGHT_CHUNK,
                        acp.UPDATE_AGENT_THOUGHT,
                    ):
                        if not settings.show_thought:
                            continue
                        text = acp.extract_text(update.get("content"))
                        if text:
                            self._emit_reasoning(
                                turn,
                                str(update.get("messageId") or "thought_0"),
                                text,
                            )
                    elif kind == acp.UPDATE_STATE:
                        state = update.get("state", "")
                        if state == acp.STATE_IDLE:
                            stop_reason = str(update.get("stopReason") or "")
                            error_msg = str(update.get(acp.KEY_ERROR_MSG) or "")
                            break
                        if state == acp.STATE_REQUIRES_ACTION:
                            req_state, pending = (
                                await approval_mod.wait_permission_state(
                                    session, approval_seq
                                )
                            )
                            if req_state == "auto":
                                approval_seq = int(
                                    getattr(session, "approval_seq", approval_seq)
                                )
                                continue
                            if req_state == "manual" and pending is not None:
                                if pending[0] in approval_seen:
                                    continue
                                approval_seen.add(pending[0])
                            elif req_state == "unknown":
                                if approval_generic:
                                    continue
                                approval_generic = True
                            else:
                                continue
                            hint = runner_mod.permission_hint(session)
                            transcript.add_progress(hint)
                            await event.send(runner_mod.MessageChain().message(hint))
                    elif kind == acp.UPDATE_TOOL_CALL:
                        self._emit_tool(turn, update)
                    elif kind == acp.UPDATE_USAGE:
                        logger.debug(
                            "%s: 群 %s 上下文用量 %s",
                            LOG_PREFIX,
                            session.key,
                            acp.usage_of(update),
                        )
                    else:
                        logger.debug(
                            "%s: 群 %s 忽略事件 %s", LOG_PREFIX, session.key, kind
                        )
        except Exception as exc:  # noqa: BLE001 - 统一转成内核错误事件
            logger.error(
                "%s: 群 %s 执行出错：%s",
                LOG_PREFIX,
                getattr(session, "key", ""),
                exc,
                exc_info=True,
            )
            return TurnResult(
                status=TurnStatus.FAILED,
                error=RuntimeErrorInfo(code="execution_failed", message=str(exc)),
                reason="error",
            )
        finally:
            session.clear_prompt_grant()
            unsubscribe()
            session.touch()

        if error_msg:
            body = transcript.text()
            detail = f"Alkaid0 报错：{error_msg}"
            if body:
                detail = f"{body}\n\n{detail}"
            return TurnResult(
                status=TurnStatus.FAILED,
                error=RuntimeErrorInfo(code="acp_error", message=detail),
                reason="error",
            )
        if stop_reason == acp.STOP_REASON_CANCELLED:
            return TurnResult(
                status=TurnStatus.CANCELLED,
                reason="cancelled",
                error=RuntimeErrorInfo(code="cancelled", message="本轮已终止"),
            )

        # 表情包清理器可能压着半截文本（正好停在 ``&&`` 中间），收尾时吐出来。
        tail = meme.flush() if meme is not None else ""
        if tail:
            tail_parts = (
                cq_filter.feed(tail) if cq_filter is not None else [("text", tail)]
            )
            if at_filter is not None:
                expanded: list = []
                for kind, value in tail_parts:
                    if kind == "text":
                        expanded.extend(at_filter.feed(value))
                    else:
                        expanded.append((kind, value))
                tail_parts = expanded
            _emit_parts(tail_parts, last_text_id)

        if cq_filter is not None:
            _emit_parts(cq_filter.finish(), last_text_id)
        if at_filter is not None:
            _emit_parts(at_filter.finish(), last_text_id)
        if cq_filter is not None or at_filter is not None:
            content_parts: list[T.Any] = []
            if visible_parts:
                content_parts.append(PlainOutput(text="".join(visible_parts)))
            content_parts.extend(pending_components)
            try:
                turn.emit(
                    MessageCompleted(
                        message_id=last_text_id,
                        content=tuple(content_parts),
                    )
                )
            except Exception:  # noqa: BLE001 - 终端事件后不再补发
                pass

        raw_body = transcript.text()
        body = "".join(visible_parts)
        logger.info(
            "%s: 群 %s native 收尾：原文 %d 字，可见正文 %d 字，表情包联动=%s",
            LOG_PREFIX,
            session.key,
            len(raw_body),
            len(body),
            "关" if meme is None else "开",
        )
        prepared: dict | None = None
        if meme is not None and raw_body:
            _, tags = meme.parse(raw_body)
            logger.info(
                "%s: 群 %s 表情包解析结果：tags=%s，标记后正文 %d 字",
                LOG_PREFIX,
                session.key,
                tags,
                len(raw_body) - len(body),
            )
            if tags:
                prepared = await meme.build(tags)
                logger.info(
                    "%s: 群 %s 表情包取图结果：%s",
                    LOG_PREFIX,
                    session.key,
                    "无图"
                    if prepared is None
                    else f"{len(prepared.get('images') or [])} 张 {prepared.get('tags')}",
                )
        if prepared is not None:
            # native 渲染下内核不会替我们发图：取好图后主动发一次。
            await meme.send_images(prepared)

        result_content: tuple = ()
        if body:
            result_content = (PlainOutput(text=body),)
        elif raw_body:
            # 纯表情回复（标记已去掉，可见正文为空）：有组件、没内容，
            # 内核会跳过空正文而不补兜底错误。
            result_content = (PlainOutput(text=""),)
        return TurnResult(
            status=TurnStatus.COMPLETED,
            content=result_content,
            reason="completed",
        )

    @staticmethod
    def _emit_text(turn: AgentTurn, message_id: str, text: str) -> None:
        try:
            turn.emit(TextDelta(message_id=message_id, part_index=0, text=text))
        except Exception:  # noqa: BLE001 - 终端事件后不再补发
            pass

    @staticmethod
    def _emit_reasoning(turn: AgentTurn, message_id: str, text: str) -> None:
        try:
            from astrbot.core.agent.events import ReasoningDelta
        except ImportError:  # AstrBot < 4.30
            return
        try:
            turn.emit(ReasoningDelta(message_id=message_id, part_index=0, text=text))
        except Exception:  # noqa: BLE001 - 同上
            pass

    @staticmethod
    def _emit_tool(turn: AgentTurn, update: dict) -> None:
        """把工具调用状态翻译成 ``ToolStarted`` / ``ToolFinished``。"""
        status = str(update.get("status") or "")
        if status == acp.TOOL_STATUS_STREAMING:
            return
        call_id = str(update.get("toolCallId") or "")
        name = (
            runner_mod._calling_name(update)
            or runner_mod._tool_title(update)
            or "tool"
        )
        try:
            if status == acp.TOOL_STATUS_PENDING:
                turn.emit(
                    ToolStarted(
                        execution_id=call_id or name,
                        call_id=call_id or name,
                        name=name,
                        arguments={},
                    )
                )
            elif status == acp.TOOL_STATUS_COMPLETED:
                turn.emit(
                    ToolFinished(
                        execution_id=call_id or name,
                        call_id=call_id or name,
                        status=TurnStatus.COMPLETED,
                    )
                )
            elif status == acp.TOOL_STATUS_CANCELLED:
                turn.emit(
                    ToolFinished(
                        execution_id=call_id or name,
                        call_id=call_id or name,
                        status=TurnStatus.CANCELLED,
                    )
                )
        except Exception:  # noqa: BLE001 - 终端事件后不再补发
            pass

    # ── 插件自己发送（表情包 / CQ / at）────────────────────
    async def _run_plugin_send(self, slot: TurnSlot, event: T.Any) -> TurnResult:
        """``native_render=False``：复用旧 Runner 的发送逻辑，自己发消息。"""
        key = runner_mod.object_key(event)
        cwd = self._runner._cwd_for(key, event)
        # 旧路径需要流式标记来正确处理表情包（自己发图）
        self._runner.streaming = True
        final_chain = None
        try:
            async for response in self._runner._run_gated(slot, key, cwd, event):
                if response.type in ("llm_result", "err"):
                    final_chain = response.data.get("chain")
        except Exception as exc:  # noqa: BLE001 - 交给内核错误消息
            return TurnResult(
                status=TurnStatus.FAILED,
                error=RuntimeErrorInfo(code="execution_failed", message=str(exc)),
                reason="error",
            )
        if final_chain is not None and getattr(final_chain, "chain", None):
            try:
                await event.send(final_chain)
            except Exception as exc:  # noqa: BLE001 - 发送失败只记日志
                logger.warning("%s: 群 %s 发送回复失败：%s", LOG_PREFIX, key, exc)
        return TurnResult(status=TurnStatus.COMPLETED, reason="completed")
