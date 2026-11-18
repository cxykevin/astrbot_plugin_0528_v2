"""引用消息（``Reply``）→ 提示词上下文 + 图片引用。

群里有人回复 / 引用一条更早的消息时，如果那条消息还没发给过当前 alkaid0 会话，
就把它的正文（以及图片）补进这一轮的提示词里 —— 否则模型只看到「你在说什么」，
看不到被引用的内容。

「发过没有」由 :mod:`acp.pool` 维护（每会话最近 32 条消息 ID）；这里只负责从事件里
认出引用的消息、拼出一段可读的上下文，并把图片引用交给调用方。

QQ 官方机器人（``qq_official`` / ``qq_official_webhook``）的引用内容不一定在
``Reply`` 里：适配器只在 ``message_type == 103`` 时才填 ``message_str`` / ``chain``，
更多时候 ``Reply`` 只有 ID。原始载荷（``raw_message.msg_elements``）里的
``content`` 与 ``attachments`` 才是真正的引用正文与图片，所以这里再兜底读一份。
引用正文里的 CQ 码（跨平台转发的消息会留下）会被换成可读文本，图片码里的 URL
也当图片一起带上。
"""

from __future__ import annotations

import re
import typing as T
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from astrbot.core.message.components import At, Face, Image, Plain, Reply

from . import at_parse, cq_parse

#: 引用上下文的开头（带发送者时是 ``[引用消息｜昵称(QQ)]``）。
QUOTE_HEADER = "[引用消息{who}]"
#: 引用上下文的结尾。
QUOTE_FOOTER = "[/引用消息]"

#: 附件名里算图片的后缀（QQ 官方有时不给 ``content_type``）。
_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})

#: 非文本组件在引用正文里的占位（按 ``ComponentType`` 取值）。
_COMPONENT_LABELS = {
    "Record": "[语音]",
    "Video": "[视频]",
    "File": "[文件]",
    "Forward": "[合并转发]",
    "Json": "[卡片]",
    "Share": "[分享]",
    "Poke": "[戳一戳]",
    "Dice": "[骰子]",
    "RPS": "[猜拳]",
    "Shake": "[窗口抖动]",
}


@dataclass(frozen=True)
class QuoteInfo:
    """一条引用消息的内容（消息 ID / 发送者 / 正文 / 图片引用）。"""

    message_id: str = ""
    who: str = ""
    text: str = ""
    images: tuple[str, ...] = ()

    def empty(self) -> bool:
        """没有正文也没有图片 —— 没有可补进提示词的东西。"""
        return not self.text and not self.images


def message_id_of(event: T.Any) -> str:
    """取消息事件的消息 ID（取不到时返回空串）。"""
    obj = getattr(event, "message_obj", None)
    mid = getattr(obj, "message_id", "") if obj is not None else ""
    return str(mid).strip() if mid is not None else ""


def find_reply(event: T.Any) -> Reply | None:
    """在事件的消息链里找第一条引用消息（``Reply``）；没有就返回 None。"""
    obj = getattr(event, "message_obj", None)
    chain = getattr(obj, "message", None) if obj is not None else None
    if not isinstance(chain, (list, tuple)):
        return None
    for component in chain:
        if isinstance(component, Reply):
            return component
    return None


def reply_id(reply: Reply | None) -> str:
    """引用消息指向的消息 ID（取不到时返回空串）。"""
    if reply is None:
        return ""
    mid = getattr(reply, "id", "")
    return str(mid).strip() if mid is not None else ""


def _component_text(component: T.Any) -> str:
    """把一个消息段转成适合塞进引用上下文的短文本。"""
    if isinstance(component, Plain):
        return str(getattr(component, "text", "") or "")
    if isinstance(component, At):
        name = str(getattr(component, "name", "") or "").strip()
        qq = str(getattr(component, "qq", "") or "").strip()
        if name:
            return f"@{name}"
        return f"@{qq}" if qq else "@"
    if isinstance(component, Face):
        return "[表情]"
    kind = getattr(getattr(component, "type", None), "value", "")
    return _COMPONENT_LABELS.get(str(kind), "")


def reply_text(reply: Reply) -> str:
    """引用消息的正文：优先用它解析好的 ``message_str``，否则从消息链拼。"""
    text = str(getattr(reply, "message_str", "") or "").strip()
    if text:
        return text
    chain = getattr(reply, "chain", None)
    if not isinstance(chain, (list, tuple)):
        return ""
    return "".join(
        _component_text(component)
        for component in chain
        if not isinstance(component, (Image, Reply))
    ).strip()


def reply_image_refs(reply: Reply) -> tuple[str, ...]:
    """引用消息里的图片引用（按出现顺序去重；交给 ``resolve_prompt_images`` 解析）。"""
    chain = getattr(reply, "chain", None)
    if not isinstance(chain, (list, tuple)):
        return ()
    refs: list[str] = []
    seen: set[str] = set()
    for component in chain:
        if not isinstance(component, Image):
            continue
        ref = (
            getattr(component, "url", "")
            or getattr(component, "file", "")
            or getattr(component, "path", "")
            or ""
        )
        text = str(ref).strip()
        if text and text not in seen:
            seen.add(text)
            refs.append(text)
    return tuple(refs)


def _sender_label(reply: Reply) -> str:
    """引用的发送者：``昵称(QQ)``，缺什么省什么。"""
    name = str(getattr(reply, "sender_nickname", "") or "").strip()
    sid = str(getattr(reply, "sender_id", "") or "").strip()
    if name and sid and name != sid:
        return f"{name}({sid})"
    return name or sid


def info_from_reply(reply: Reply) -> QuoteInfo:
    """``Reply`` 组件里的引用内容。"""
    return QuoteInfo(
        message_id=reply_id(reply),
        who=_sender_label(reply),
        text=reply_text(reply),
        images=reply_image_refs(reply),
    )


# ── QQ 官方机器人的原始载荷 ──────────────────────────────────────────
def _field(obj: T.Any, name: str, default: T.Any = None) -> T.Any:
    """从 dict 或对象上取字段（两种形状都认）。"""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _raw_message(event: T.Any) -> T.Any:
    """事件里的平台原始消息对象（QQ 官方是 botpy 的 message）。"""
    obj = getattr(event, "message_obj", None)
    return getattr(obj, "raw_message", None) if obj is not None else None


def _raw_data(raw: T.Any) -> Mapping:
    """平台原始 JSON（拿不到时给个空 Mapping）。"""
    data = getattr(raw, "raw_data", None)
    return data if isinstance(data, Mapping) else {}


def _scene_ext(raw: T.Any) -> dict[str, str]:
    """``message_scene.ext`` 里的 ``key=value`` 列表 → 字典。"""
    scene = getattr(raw, "message_scene", None)
    if scene is None:
        scene = _raw_data(raw).get("message_scene")
    ext = _field(scene, "ext", None)
    data: dict[str, str] = {}
    if isinstance(ext, (list, tuple)):
        for item in ext:
            key, sep, value = str(item).partition("=")
            if sep and key.strip():
                data[key.strip()] = value.strip()
    return data


def _reference_id(raw: T.Any) -> str:
    """被引用消息的 ID（``message_reference.message_id`` / ``ref_msg_idx``）。

    QQ 官方现在的引用消息（``message_type == 103``）不一定给 ``message_reference``：
    引用索引在 ``message_scene.ext`` 的 ``ref_msg_idx`` 里，``msg_elements`` 里的元素
    也常常没有 ``id``。两种都认；全都没有时返回空串（引用内容照样补，只是没法去重）。
    """
    reference = getattr(raw, "message_reference", None)
    if reference is None:
        reference = _raw_data(raw).get("message_reference")
    message_id = str(_field(reference, "message_id", "") or "").strip()
    return message_id or _scene_ext(raw).get("ref_msg_idx", "")


def _is_quoted_type(raw: T.Any) -> bool:
    """QQ 官方把「引用消息」标成 ``message_type == 103``。"""
    message_type = getattr(raw, "message_type", None)
    if message_type is None:
        message_type = _raw_data(raw).get("message_type")
    try:
        return int(message_type or 0) == 103
    except (TypeError, ValueError):
        return False


def _quoted_element(event: T.Any, raw: T.Any) -> Mapping | None:
    """引用消息在 ``msg_elements`` 里的那一段（可以是 dict，也可能是对象）。

    有些版本会把本条消息自己的元素也放进来，ID 与当前消息相同时判为「不是引用」。
    """
    elements = getattr(raw, "msg_elements", None)
    if not isinstance(elements, (list, tuple)) or not elements:
        elements = _raw_data(raw).get("msg_elements")
    if not isinstance(elements, (list, tuple)) or not elements:
        return None
    element = elements[0]
    if not isinstance(element, Mapping):
        if element is None:
            return None
        element = {
            "id": _field(element, "id", ""),
            "message_id": _field(element, "message_id", ""),
            "content": _field(element, "content", ""),
            "attachments": _field(element, "attachments", None),
        }
    element_id = str(element.get("id") or element.get("message_id") or "").strip()
    current_id = message_id_of(event)
    if element_id and current_id and element_id == current_id:
        return None
    if not element_id:
        # 没有 ID 可对：正文与当前消息一模一样时，多半放的是本条消息本身。
        obj = getattr(event, "message_obj", None)
        current_text = str(getattr(obj, "message_str", "") or "").strip()
        element_text = str(element.get("content") or "").strip()
        if current_text and current_text == element_text:
            return None
    return element


#: QQ 官方正文里的 at 标记（``<qqbot-at-user id="…"/>`` / ``<@!123>`` / 全体）。
_QQ_AT_MARKUP = re.compile(
    r"<qqbot-at-user\s+id=\"(?P<openid>[^\"]*)\"\s*/>"
    r"|(?P<everyone><qqbot-at-everyone\s*/>)"
    r"|<@!?(?P<id>[^>\s]+)>"
)


def _qq_markup_text(text: str) -> str:
    """QQ 官方正文里的 at 标记 → ``@openid`` / ``@全体成员``；其它字符不动。

    QQ 官方把 at 写成标记而不是 CQ 码，引用正文里可能原样带着 —— 直接塞给模型
    既难读也容易让它照抄。
    """
    if not text:
        return ""

    def _replace(match: re.Match[str]) -> str:
        if match.group("everyone"):
            return "@全体成员"
        return f"@{match.group('openid') or match.group('id') or ''}"

    return _QQ_AT_MARKUP.sub(_replace, text)


def _normalize_url(url: T.Any) -> str:
    """QQ 官方附件 URL 可能少了协议头，这里补齐。"""
    text = str(url or "").strip()
    if not text:
        return ""
    if text.startswith(("http://", "https://", "data:", "base64://", "file://")):
        return text
    if text.startswith("//"):
        return f"https:{text}"
    return f"https://{text}"


def _attachment_images(attachments: T.Any) -> tuple[str, ...]:
    """附件列表里的图片 URL（``content_type`` 或后缀认图片，按顺序去重）。"""
    if not isinstance(attachments, (list, tuple)):
        return ()
    refs: list[str] = []
    seen: set[str] = set()
    for attachment in attachments:
        if attachment is None:
            continue
        content_type = str(
            _field(attachment, "content_type", "")
            or _field(attachment, "contentType", "")
            or ""
        ).lower()
        filename = str(
            _field(attachment, "filename", "") or _field(attachment, "name", "") or ""
        )
        url = _normalize_url(_field(attachment, "url", ""))
        if not url or url in seen:
            continue
        ext = Path(filename).suffix.lower()
        if content_type.startswith("image") or ext in _IMAGE_EXTS:
            seen.add(url)
            refs.append(url)
    return tuple(refs)


def qq_official_quote(event: T.Any) -> QuoteInfo | None:
    """QQ 官方机器人事件里被引用的那条消息（从原始载荷兜底读取）。

    只有确实存在引用（``message_reference`` 或 ``message_type == 103``）时才读，
    避免把用户本条消息自己当成引用补进提示词。
    """
    if at_parse.platform_of(event) not in cq_parse.QQ_OFFICIAL_PLATFORMS:
        return None
    raw = _raw_message(event)
    if raw is None:
        return None
    reference_id = _reference_id(raw)
    if not reference_id and not _is_quoted_type(raw):
        return None
    element = _quoted_element(event, raw)
    if element is None:
        return None
    message_id = str(
        reference_id or element.get("id") or element.get("message_id") or ""
    ).strip()
    text = str(element.get("content") or "").strip()
    images = _attachment_images(element.get("attachments"))
    if not text and not images:
        return None
    return QuoteInfo(message_id=message_id, text=text, images=images)


# ── 合并 / 组装 ──────────────────────────────────────────────────────
def _merge_refs(first: T.Iterable[str], second: T.Iterable[str]) -> tuple[str, ...]:
    """按顺序合并图片引用并去重。"""
    merged: list[str] = []
    seen: set[str] = set()
    for ref in (*first, *second):
        text = str(ref or "").strip()
        if text and text not in seen:
            seen.add(text)
            merged.append(text)
    return tuple(merged)


def _merge(base: QuoteInfo, extra: QuoteInfo) -> QuoteInfo:
    """``Reply`` 里的内容优先，缺的用原始载荷补，图片合并去重。"""
    return QuoteInfo(
        message_id=base.message_id or extra.message_id,
        who=base.who or extra.who,
        text=base.text or extra.text,
        images=_merge_refs(base.images, extra.images),
    )


def quote_of(event: T.Any) -> QuoteInfo:
    """这一轮要补的引用内容（``Reply`` + QQ 官方原始载荷）。"""
    reply = find_reply(event)
    info = info_from_reply(reply) if reply is not None else QuoteInfo()
    extra = qq_official_quote(event)
    if extra is not None:
        info = _merge(info, extra)
    if info.empty():
        return info
    dialect = cq_parse.platform_kind(event)
    if dialect:
        text = info.text
        if dialect == cq_parse.DIALECT_QQ_OFFICIAL:
            # QQ 官方把 at 写成 <qqbot-at-user id="…"/> 之类的标记，不是 CQ 码。
            text = _qq_markup_text(text)
        # 引用正文里可能留着 CQ 码（跨平台转发 / 老消息）：换成可读文本，
        # 图片码里的 URL 也当图片一起带给模型。
        info = QuoteInfo(
            message_id=info.message_id,
            who=info.who,
            text=cq_parse.plain_text(text).strip(),
            images=_merge_refs(info.images, cq_parse.image_refs(info.text)),
        )
    return info


def quote_context(
    event: T.Any, *, was_sent: T.Callable[[str], bool]
) -> tuple[str, tuple[str, ...]]:
    """生成引用上下文与图片引用。

    Args:
        event: AstrBot 消息事件。
        was_sent: 判断某条消息 ID 是否已经发给过当前会话（引用它就不必重复带）。

    Returns:
        ``(上下文文本, 引用里的图片引用)``。没有引用 / 已经发过 / 引用内容为空时返回
        ``("", ())``。
    """
    info = quote_of(event)
    if info.empty():
        return "", ()
    # 取不到被引用消息的 ID 时没法判重，但内容该补还是要补（QQ 官方的引用元素
    # 经常既没有 id 也没有 message_reference）。
    if info.message_id and was_sent(info.message_id):
        return "", ()

    header = QUOTE_HEADER.format(who=f"｜{info.who}" if info.who else "")
    lines = [header, info.text or "[图片]"]
    if info.images:
        lines.append(f"（附图 {len(info.images)} 张）")
    lines.append(QUOTE_FOOTER)
    return "\n".join(lines), info.images
