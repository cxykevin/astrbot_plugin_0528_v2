"""把回复文本里的 OneBot CQ 码翻译成 AstrBot 组件。

开启 ``cq_parse_enable`` 后：

* 只认这几种：``at`` / ``face`` / ``poke`` / ``dice`` / ``rps`` / ``shake``；
* 其它 CQ 码（image、json、xml、合并转发、mface 等）一律从文本里删掉，不显示；
* 只有 OneBot（aiocqhttp）与 QQ 官方机器人会构造组件；前者做全部类型，
  后者只做 ``at``（官方机器人发不了别的组件，构造出来也会被忽略）。
  其它平台只删除、不显示。

CQ 码里常见的转义（``&#91;`` / ``&#93;`` / ``&#44;`` / ``&amp;``）也认。

另外给引用上下文提供两个纯文本工具：:func:`plain_text` 把 CQ 码换成
可读文本（``@QQ号`` / ``[图片]`` …），:func:`image_refs` 捞出图片码里的引用。
"""

from __future__ import annotations

import re
import typing as T

from astrbot.api.message_components import RPS, At, AtAll, Dice, Face, Poke, Shake

from . import at_parse

#: CQ 码开始 / 结束（原始形式与转义形式）。
_RAW_START = "[CQ:"
_RAW_END = "]"
_ESC_START = "&#91;CQ:"
_ESC_END = "&#93;"

#: 流式时最多为一个还没闭合的 CQ 码压多少字；超过就肯定不是 CQ 码。
_MAX_CQ_LEN = 2048

#: QQ 官方机器人平台名（WebSocket 与 Webhook 两个适配器共用同一套解析）。
QQ_OFFICIAL_PLATFORMS = frozenset({"qq_official", "qq_official_webhook"})

#: 构造组件的「方言」：OneBot 认识全部支持的 CQ 码；QQ 官方机器人只做 ``at``
#: （其它组件它发送时直接忽略，等于删掉，不如一开始就不构造）。
DIALECT_ONEBOT = "onebot"
DIALECT_QQ_OFFICIAL = "qq_official"

#: CQ 类型只允许这些字符。
_TYPE_RE = re.compile(r"[A-Za-z0-9_.-]*")

#: 完整的 CQ 码：``[CQ:type,key=value,...]`` 或转义后的
#: ``&#91;CQ:type,key=value,...&#93;``。
CQ_PATTERN = re.compile(
    r"(?:\[CQ:(?P<raw_type>[A-Za-z0-9_.-]+)(?P<raw_args>(?:,[^\]]*)?)\])"
    r"|(?:&#91;CQ:(?P<esc_type>[A-Za-z0-9_.-]+)"
    r"(?P<esc_args>(?:,(?:(?!&#93;).)*)?)&#93;)"
)


def platform_kind(event: T.Any) -> str:
    """这个事件用哪种「组件方言」：``onebot`` / ``qq_official`` / 空串（不构造）。

    QQ 官方机器人（WebSocket 与 Webhook 两个适配器）也认 ``at``：
    它的 at 参数是 openid，AstrBot 发送时会写成 ``<qqbot-at-user id="…"/>``。
    """
    name = at_parse.platform_of(event)
    if name in at_parse.ONEBOT_PLATFORMS:
        return DIALECT_ONEBOT
    if name in QQ_OFFICIAL_PLATFORMS:
        return DIALECT_QQ_OFFICIAL
    return ""


def platform_supported(event: T.Any) -> bool:
    """这个事件能不能构造 CQ 码对应的组件（OneBot 或 QQ 官方机器人）。"""
    return bool(event is not None and platform_kind(event))


# ── 参数解析 ──────────────────────────────────────────────────────────
def _unescape(text: str) -> str:
    """还原 CQ 码里的 HTML 实体转义。"""
    return (
        (text or "")
        .replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def _parse_args(raw: str) -> dict[str, str]:
    """``,key=value,key=value`` → 字典（键大小写不敏感）。"""
    params: dict[str, str] = {}
    for item in (raw or "").lstrip(",").split(","):
        key, sep, value = item.partition("=")
        if not sep:
            continue
        key = key.strip().lower()
        if key:
            params[key] = _unescape(value)
    return params


# ── CQ → 组件 ─────────────────────────────────────────────────────────
def _component(
    kind: str,
    params: T.Mapping[str, str],
    *,
    enabled: bool,
    dialect: str = DIALECT_ONEBOT,
) -> T.Any | None:
    """把一个 CQ 码转成组件；不处理的类型返回 ``None``（调用方会删掉它）。"""
    if not enabled:
        return None
    kind = kind.lower()
    if kind == "at":
        qq = (params.get("qq") or "").strip()
        if not qq:
            return None
        if qq.lower() == "all":
            # QQ 官方机器人发不了全体 at（发送时会被跳过），当作不支持的码删掉。
            return None if dialect == DIALECT_QQ_OFFICIAL else AtAll()
        if dialect == DIALECT_QQ_OFFICIAL:
            # 官方机器人 at 的是 openid（不是数字 QQ 号）。模型经常把普通 QQ 号
            # 写进 CQ，发出去 QQ 会报 40034109（qqbot-at-user参数解析失败），
            # 整条回复都发不出去；数字写法直接丢掉，别让它拖垮正文。
            return None if qq.isdigit() else At(qq=qq)
        return At(qq=qq) if qq.isdigit() else None
    if dialect == DIALECT_QQ_OFFICIAL:
        # 其余组件 QQ 官方机器人都发不了，构造出来也只是被忽略 —— 直接删掉。
        return None
    if kind == "face":
        raw = (params.get("id") or "").strip()
        return Face(id=int(raw)) if raw.isdigit() else None
    if kind == "poke":
        target = (params.get("id") or params.get("qq") or "").strip()
        if not target:
            return None
        poke_type = (params.get("type") or "").strip() or None
        return Poke(poke_type=poke_type, id=target)
    if kind == "dice":
        return Dice()
    if kind == "rps":
        return RPS()
    if kind == "shake":
        return Shake()
    return None


def _match_parts(
    match: re.Match[str],
) -> tuple[str, dict[str, str]]:
    """从正则匹配里取出 ``(类型, 参数字典)``。"""
    kind = match.group("raw_type") or match.group("esc_type") or ""
    raw = match.group("raw_args") or match.group("esc_args") or ""
    return kind, _parse_args(raw)


def parts_of(
    text: str,
    *,
    components: bool = True,
    dialect: str = DIALECT_ONEBOT,
) -> list[at_parse.Part]:
    """按出现顺序拆文本：``("text", 文本)`` / ``("component", 组件)``。

    Args:
        text: 一段回复正文。
        components: 是否真的构造组件。不构造组件的平台传 ``False`` —— 这时
            所有 CQ 码仍然会被删掉，只是不会变成组件。
        dialect: 构造组件用哪种方言（:data:`DIALECT_ONEBOT` /
            :data:`DIALECT_QQ_OFFICIAL`）；只有 ``components`` 为真时有意义。
    """
    if not text:
        return []
    parts: list[at_parse.Part] = []
    position = 0
    for match in CQ_PATTERN.finditer(text):
        if match.start() > position:
            parts.append(("text", text[position : match.start()]))
        kind, params = _match_parts(match)
        component = _component(
            kind, params, enabled=components, dialect=dialect
        )
        if component is not None:
            parts.append(("component", component))
        # 不支持的 CQ 码直接跳过：片段被删掉，不会显示原文。
        position = match.end()
    if position < len(text):
        parts.append(("text", text[position:]))
    return parts


# ── CQ → 可读文本（引用上下文用）────────────────────────────────────
#: 非文本 CQ 码在纯文本里的占位（``at`` 单独处理）。
_TEXT_LABELS = {
    "face": "[表情]",
    "mface": "[表情]",
    "poke": "[戳一戳]",
    "dice": "[骰子]",
    "rps": "[猜拳]",
    "shake": "[窗口抖动]",
    "image": "[图片]",
    "record": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "forward": "[合并转发]",
    "node": "[合并转发]",
    "json": "[卡片]",
    "xml": "[卡片]",
    "share": "[分享]",
}

#: 图片码里 ``file`` 参数能被媒体工具识别的引用前缀（裸 base64 也认）。
_IMAGE_REF_PREFIXES = ("http://", "https://", "base64://", "data:")


def _plain_label(kind: str, params: T.Mapping[str, str]) -> str:
    """一个 CQ 码在纯文本里的样子（不认识的返回空串 = 删掉）。"""
    kind = kind.lower()
    if kind == "at":
        qq = (params.get("qq") or "").strip()
        if not qq:
            return ""
        return "@全体成员" if qq.lower() == "all" else f"@{qq}"
    return _TEXT_LABELS.get(kind, "")


def plain_text(text: str) -> str:
    """把一段文本里的 CQ 码换成可读文本（引用上下文 / 提示词用）。

    ``at`` 变成 ``@QQ号``（``all`` 变成 ``@全体成员``），常见的非文本类型
    换成 ``[图片]`` 这类占位；其余不认识的 CQ 码直接删掉。
    没有 CQ 码时原样返回（不做任何其它清洗）。
    """
    if not text:
        return ""
    out: list[str] = []
    position = 0
    for match in CQ_PATTERN.finditer(text):
        if match.start() > position:
            out.append(text[position : match.start()])
        kind, params = _match_parts(match)
        out.append(_plain_label(kind, params))
        position = match.end()
    if position < len(text):
        out.append(text[position:])
    return "".join(out)


def image_refs(text: str) -> tuple[str, ...]:
    """文本里 ``[CQ:image,…]`` 的图片引用（按出现顺序去重）。

    ``url`` 优先；没有 ``url`` 时用 ``file``，但只认媒体工具能解析的引用
    （http(s) / ``base64://`` / ``data:``），裸文件名不当图片。
    """
    if not text:
        return ()
    refs: list[str] = []
    seen: set[str] = set()
    for match in CQ_PATTERN.finditer(text):
        kind, params = _match_parts(match)
        if kind.lower() != "image":
            continue
        for candidate in (params.get("url"), params.get("file")):
            ref = (candidate or "").strip()
            if not ref or not ref.lower().startswith(_IMAGE_REF_PREFIXES):
                continue
            if ref not in seen:
                seen.add(ref)
                refs.append(ref)
            break
    return tuple(refs)


# ── 流式分片 ──────────────────────────────────────────────────────────
def _pending_len(text: str) -> int:
    """尾部还有多长可能是「还没闭合的 CQ 码」（0 表示不用压）。"""
    limit = min(len(text), _MAX_CQ_LEN)
    window_start = len(text) - limit
    raw_start = text.rfind(_RAW_START, window_start)
    esc_start = text.rfind(_ESC_START, window_start)
    start = max(raw_start, esc_start)
    if start < 0:
        # 文本尾部可能只到了 `[` / `[C` / `[CQ`（或 `&#91` 的前缀），
        # rfind 找不到完整的 `[CQ:`，但也要先压住，等下一个增量再判断。
        for prefix_len in range(1, len(_RAW_START)):
            if text.endswith(_RAW_START[:prefix_len]):
                return prefix_len
        for prefix_len in range(1, len(_ESC_START)):
            if text.endswith(_ESC_START[:prefix_len]):
                return prefix_len
        return 0
    tail = text[start:]
    if _RAW_START.startswith(tail) or _ESC_START.startswith(tail):
        # 增量只到 `[` / `[C` / `[CQ`（或 `&#91` 的前缀）：先压住，
        # 否则流式会把 `[` 先发出去，后续 `CQ:...` 就拼不回组件了。
        return len(tail)
    if tail.startswith(_RAW_START):
        if _RAW_END in tail:
            return 0
        body = tail[len(_RAW_START) :]
    else:
        if _ESC_END in tail:
            return 0
        body = tail[len(_ESC_START) :]
    type_part = body.split(",", 1)[0]
    return len(tail) if _TYPE_RE.fullmatch(type_part) else 0


class CqFilter:
    """流式预览用的 CQ 码清理器。

    增量到达时，把完整 CQ 码转成组件（或删掉），并把尾部可能还没闭合的
    ``[CQ:…`` 先压住；收尾时 :meth:`finish` 把剩下的文本处理掉。
    """

    def __init__(
        self,
        *,
        components: bool = True,
        dialect: str = DIALECT_ONEBOT,
    ) -> None:
        self.components = components
        self.dialect = dialect
        self._buffer = ""

    def feed(self, text: str) -> list[at_parse.Part]:
        """喂一段增量，返回现在就能发出去的片段。"""
        buf = self._buffer + (text or "")
        keep = _pending_len(buf)
        cut = len(buf) - keep
        ready = buf[:cut]
        self._buffer = buf[cut:]
        return parts_of(
            ready, components=self.components, dialect=self.dialect
        )

    def finish(self) -> list[at_parse.Part]:
        """收尾：处理还压着的半截文本（未闭合的 CQ 码会原样留下）。"""
        rest, self._buffer = self._buffer, ""
        return parts_of(rest, components=self.components, dialect=self.dialect)
