"""审核认领看板的纯逻辑：不 import 框架，可以单独测试。

稿件状态：open（待认领）→ claimed（有人认领）或 assigned（超时指派）→ done。
审核人是怎么来的（认领 / 指派）单独记在 ``via`` 里，标记完成后统计仍然分得清。
"""

from __future__ import annotations

import difflib
import re
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

OPEN = "open"
CLAIMED = "claimed"
ASSIGNED = "assigned"
DONE = "done"
ACTIVE = (OPEN, CLAIMED, ASSIGNED)
REVIEWED = (CLAIMED, ASSIGNED, DONE)

VIA_CLAIM = "claim"
VIA_ASSIGN = "assign"

STATE_VERSION = 2
TITLE_MAX = 40
# 已处理的关键消息（提交、认领、文件）最多记这么多条，用于重载后的幂等处理。
HANDLED_LIMIT = 3000
# 仅在这个时间窗内把同 message_id 当作重放，避免协议端重启/清库复用 ID 时误吞新消息。
REPLAY_WINDOW_SECONDS = 600

# 触发词和标题之间的分隔符。《》“”保留原样；成对括号仅在完整包裹整个标题时剥离。
LEAD = " \t\r\n:：，,。.、-—－~～"
TRAIL = " \t\r\n:：，,。.、-—－~～"
WRAP_PAIRS = {"(": ")", "[": "]", "（": "）", "【": "】"}
# 认领词前后的空白和结尾语气标点不算内容。
CLAIM_TRAIL = "!！?？。.~～,，、…"
CLAIM_NUM_RE = re.compile(r"^#?(\d{1,6})$")
QUOTE_NUM_RE = re.compile(r"#(\d{1,6})\b")
QUOTE_TITLE_RE = re.compile(r"《([^》]{1,60})》")
DOC_SUFFIX = re.compile(
    r"\.(docx?|md|txt|pdf|pptx?|wps|wp|xlsx?|et|dps|ofd|odt|rtf|pages|html?|csv|epub|tex|zip|rar|7z)$",
    re.I,
)
DEFAULT_DOC_EXTENSIONS = ("doc", "docx", "pdf", "md", "txt", "wps", "rtf", "odt", "pages")
URL_RE = re.compile(r"https?://\S+|mp\.weixin\.qq\.com\S*", re.I)
FORWARD_SEGMENT_TYPES = frozenset({"forward", "node", "json", "xml", "share"})
NORM_VERSION_SUFFIX = re.compile(
    r"(?:[\s_\-—－·.]+)?(?:"
    r"v\d+(?:\.\d+)*|"
    r"ver\d+(?:\.\d+)*|"
    r"rev\d+|"
    r"final\d*|"
    r"修改稿\d*|二稿|三稿|四稿|终稿|定稿|修订版\d*|返修稿\d*|初稿|改稿\d*|修改版\d*|审校版\d*|校对版\d*|"
    r"\(\d+\)|（\d+）|\[\d+\]|【\d+】|"
    r"20\d{2}[-_.]?(?:0[1-9]|1[0-2])[-_.]?(?:0[1-9]|[12]\d|3[01])"
    r")$",
    re.I,
)
NORM_STRIP_RE = re.compile(r"[\s_\-—－·.,，。:：;；!！?？()（）\[\]【】《》<>\"'“”‘’/\\]+")
MONTH = re.compile(r"^(\d{4})-(0?[1-9]|1[0-2])$")
ALL_WORDS = {"all", "全部", "所有", "总览"}
THIS_WORDS = {"this", "this month", "本月"}
LAST_WORDS = {"last", "last month", "上月"}


# 时间 -------------------------------------------------------------------------------


def now(zone: ZoneInfo) -> datetime:
    return datetime.now(zone)


def stamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def parse(value: str) -> datetime:
    """存下来的时间戳；读不出来时当作很久以前，调用方按“已超时”处理。"""
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def remaining(deadline: str, current: datetime) -> timedelta:
    return parse(deadline) - current


def within_replay_window(
    recorded_iso: str, current_ts: float, window: float = REPLAY_WINDOW_SECONDS
) -> bool:
    """判断消息时间戳与已记录稿件时间是否在重放判定窗内。"""
    return abs(current_ts - parse(recorded_iso).timestamp()) <= window


def month_scope(token: str, current: datetime) -> str | None:
    """统计范围：``YYYY-MM``，None 表示全部。写法不认识时抛 ValueError。"""
    body = str(token or "").strip().lower()
    if not body or body in ALL_WORDS:
        return None
    if body in THIS_WORDS:
        return f"{current.year:04d}-{current.month:02d}"
    if body in LAST_WORDS:
        last = current.replace(day=1) - timedelta(days=1)
        return f"{last.year:04d}-{last.month:02d}"
    match = MONTH.match(body)
    if not match:
        raise ValueError(token)
    return f"{match[1]}-{int(match[2]):02d}"


# 消息判定 -----------------------------------------------------------------------------


def match_trigger(text: str, words, mentioned: bool) -> str:
    """消息以触发词开头时返回触发词，否则返回空串。

    @机器人 时可以省略触发词开头的 @：触发词 ``@审核`` 也接受“@机器人 审核”。
    触发词最后一个字若也是普通文字/数字，后面必须跟空白、标点或其他非文字字符，
    避免把“@审核员”当成“@审核”。
    """
    body = str(text or "").strip()
    for raw in words:
        word = str(raw).strip()
        if not word:
            continue
        if _trigger_prefix(body, word):
            return word
        if mentioned and word.startswith("@") and _trigger_prefix(body, word[1:]):
            return word[1:]
    return ""


def _trigger_prefix(body: str, word: str) -> bool:
    if not word or not body.startswith(word):
        return False
    if len(body) == len(word):
        return True
    # 中文、字母和数字都算文字；触发词后的空格、标点、引号、emoji 都算边界。
    return not (_is_word_char(word[-1]) and _is_word_char(body[len(word)]))


def _is_word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _wrapped_by_pair(text: str) -> bool:
    if len(text) < 2:
        return False
    opening = text[0]
    closing = WRAP_PAIRS.get(opening)
    if closing is None or text[-1] != closing:
        return False
    depth = 0
    for index, char in enumerate(text):
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index == len(text) - 1
    return False


def title_from_text(text: str, trigger: str) -> str:
    """触发词后面那一行当作标题；只写了标点或什么都没写时返回空串。"""
    lines = text.strip()[len(trigger):].strip(LEAD).splitlines()
    if not lines:
        return ""
    title = lines[0].strip(TRAIL)
    while _wrapped_by_pair(title):
        title = title[1:-1].strip(LEAD + TRAIL)
    return title[:TITLE_MAX]


def file_name(data: dict) -> str:
    """群文件段里的文件名。不同协议端字段名不一样，依次试。"""
    for key in ("name", "file_name"):
        value = str(data.get(key) or "").strip()
        if value:
            return value
    value = str(data.get("file") or "").strip()
    return value if "." in value else ""


def attachment(segments) -> str:
    """消息里第一个群文件的文件名；没有文件时返回空串。图片、合并转发不算。"""
    for part in segments or []:
        if isinstance(part, dict) and part.get("type") == "file" and isinstance(part.get("data"), dict):
            return file_name(part["data"])
    return ""


def file_title(name: str) -> str:
    """文件名去掉目录和扩展名后当标题。"""
    base = str(name or "").strip().replace("\\", "/").rpartition("/")[2]
    return DOC_SUFFIX.sub("", base)[:TITLE_MAX]


def file_extension(name: str) -> str:
    """文件名的扩展名（小写、不含点）；没有扩展名时返回空串。"""
    base = str(name or "").strip().replace("\\", "/").rpartition("/")[2]
    if "." not in base:
        return ""
    stem, _, ext = base.rpartition(".")
    return ext.strip().lower() if stem else ""


def is_doc_file(name: str, extensions=None) -> bool:
    """判断文件名是否属于自动比对识别的文档类型。"""
    ext = file_extension(name)
    if not ext:
        return False
    allowed = {
        str(item).strip().lstrip(".").lower()
        for item in (DEFAULT_DOC_EXTENSIONS if extensions is None else extensions)
        if str(item).strip().lstrip(".")
    }
    if not allowed:
        return bool(DOC_SUFFIX.search(str(name or "").strip()))
    return ext in allowed


def has_forward_segment(segments) -> bool:
    """消息里是否包含合并转发 / 卡片分享等转发类消息段。"""
    return any(
        isinstance(part, dict) and str(part.get("type") or "").lower() in FORWARD_SEGMENT_TYPES
        for part in (segments or [])
    )


def forward_reason(text: str, file_name: str, segments, keywords) -> str:
    """判断是否属于转发或非审核内容。命中时返回原因标识或关键词，否则返回空串。"""
    if has_forward_segment(segments):
        return "forward_segment"
    body = str(text or "")
    if URL_RE.search(body):
        return "url"
    fname = str(file_name or "")
    for raw in keywords or ():
        word = str(raw).strip()
        if word and (word in body or word in fname):
            return word
    return ""


def normalize_title(text: str) -> str:
    """把标题或文件名归一为可比对的核心串（去掉扩展名、版本号、修改稿后缀和标点空白）。"""
    raw = str(text or "").strip().replace("\\", "/").rpartition("/")[2]
    raw = DOC_SUFFIX.sub("", raw).strip().lower()
    while raw:
        updated = NORM_VERSION_SUFFIX.sub("", raw).strip(" \t_-—－·.()（）[]【】")
        if updated == raw:
            break
        raw = updated
    return NORM_STRIP_RE.sub("", raw)


def title_similarity(left: str, right: str) -> float:
    a, b = normalize_title(left), normalize_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def match_existing_article(
    articles: list[dict], file_name: str, *, author: str = ""
) -> tuple[dict | None, str]:
    """把新文件与已有稿件比对，命中同名文件、同归一标题或高相似标题时返回 ``(稿件, 原因)``。"""
    incoming_file = str(file_name or "").strip().lower()
    incoming_norm = normalize_title(file_name)
    best: tuple[float, dict | None, str] = (0.0, None, "")
    for article in reversed(articles):
        existing_file = str(article.get("file_name") or "").strip().lower()
        revisions = [str(item).strip().lower() for item in (article.get("revisions") or []) if item]
        if incoming_file and (incoming_file == existing_file or incoming_file in revisions):
            return article, "same_file"
        if not incoming_norm:
            continue
        candidates = [
            normalize_title(str(article.get("title") or "")),
            normalize_title(str(article.get("file_name") or "")),
        ]
        if any(cand and cand == incoming_norm for cand in candidates):
            return article, "same_title"
        threshold = 0.72 if (author and article.get("author") == author) else 0.78
        if len(incoming_norm) >= 4:
            for cand in candidates:
                if len(cand) < 4:
                    continue
                ratio = difflib.SequenceMatcher(None, incoming_norm, cand).ratio()
                if ratio >= threshold and ratio > best[0]:
                    best = (ratio, article, "similar_title")
    return best[1], best[2]


def claim_key(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).strip(CLAIM_TRAIL)


def parse_claim(text: str, words) -> tuple[bool, int]:
    """解析认领消息，返回 ``(是否认领, 指定的稿件编号或 0)``。

    支持纯认领词（``认领``、``我认领！``）以及带编号的形式（``认领 #1``、``认领 1``、``#1 认领``），
    依然避免把“谁来认领一下”“认领这篇”等闲聊当成认领。
    """
    valid = {claim_key(word) for word in words if claim_key(word)}
    if not valid:
        return False, 0
    raw = str(text or "").strip().strip(CLAIM_TRAIL).strip()
    if not raw:
        return False, 0
    whole = claim_key(raw)
    if whole in valid:
        return True, 0
    # 尝试拆出尾部或头部的 #编号（支持「认领 1」「认领#1」「#1 认领」）
    m_tail = re.match(r"^(.+?)\s*#?(\d{1,6})$", raw)
    if m_tail:
        head, num = claim_key(m_tail[1]), int(m_tail[2])
        if num > 0 and head in valid:
            return True, num
    m_head = re.match(r"^#?(\d{1,6})\s+(.+)$", raw)
    if m_head:
        num, tail = int(m_head[1]), claim_key(m_head[2])
        if num > 0 and tail in valid:
            return True, num
    return False, 0


def match_claim(text: str, words) -> bool:
    """整条消息就是一个认领词（或认领词 + 稿件编号）才算认领。"""
    return parse_claim(text, words)[0]


def extract_quote_hints(msg: dict | None) -> tuple[int, str, list[str]]:
    """从 OneBot ``get_msg`` 返回值里提取 ``(稿件编号, 文件名, 《标题》列表)``。"""
    if not isinstance(msg, dict):
        return 0, "", []
    message = msg.get("message")
    file_found = ""
    text_parts: list[str] = []
    if isinstance(message, list):
        file_found = attachment(message)
        for part in message:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("data"), dict):
                text_parts.append(str(part["data"].get("text") or ""))
    elif isinstance(message, str):
        text_parts.append(message)
    raw_message = str(msg.get("raw_message") or "")
    combined = " ".join(text_parts).strip() or raw_message
    num_match = QUOTE_NUM_RE.search(combined)
    number = int(num_match[1]) if num_match else 0
    titles = [m.strip() for m in QUOTE_TITLE_RE.findall(combined) if m.strip()]
    return number, file_found, titles


def revision_word(text: str, words, trigger: str = "") -> str:
    """消息（若传入 ``trigger`` 则排除开头触发词）里出现的第一个修改稿关键词；没有时返回空串。"""
    body = str(text or "")
    if trigger:
        stripped = body.strip()
        if stripped.startswith(trigger):
            body = stripped[len(trigger):]
    for raw in words:
        word = str(raw).strip()
        if word and word in body:
            return word
    return ""


def quoted_message(segments) -> str:
    """消息引用（回复）的那条消息的 message_id；没有引用时返回空串。"""
    for part in segments or []:
        if isinstance(part, dict) and part.get("type") == "reply" and isinstance(part.get("data"), dict):
            reply_id = str(part["data"].get("id") or "")
            if reply_id:
                return reply_id
    return ""


def mentioned_qs(segments) -> list[str]:
    """消息里所有被 @ 的具体 QQ（排除 @全体成员），按出现顺序。"""
    result = []
    for part in segments or []:
        if isinstance(part, dict) and part.get("type") == "at" and isinstance(part.get("data"), dict):
            qq = str(part["data"].get("qq") or "")
            if qq and qq != "all":
                result.append(qq)
    return result


def mentioned_qq(segments, exclude=()) -> str:
    """消息里第一个没有被排除的 @ 对象（不是 @全体成员）；没有时返回空串。"""
    skipped = {str(item) for item in exclude if str(item)}
    return next((qq for qq in mentioned_qs(segments) if qq not in skipped), "")


def leading_mentions_bot(segments, self_id: str) -> bool:
    """仅当未引用消息、且正文前明确 @ 了机器人时返回 True。

    避免引用机器人公告回复「审核 通过」、句尾顺手 @机器人、或 ``self_id`` 未知时误触发投稿。
    """
    if not self_id or quoted_message(segments):
        return False
    leading = []
    for part in segments or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        data = part.get("data")
        if kind == "at" and isinstance(data, dict):
            qq = str(data.get("qq") or "")
            if qq and qq != "all":
                leading.append(qq)
            continue
        if kind == "text" and isinstance(data, dict):
            if str(data.get("text") or "").strip():
                break
            continue
        if kind == "file":
            continue
        break
    return self_id in leading


def scope_key(adapter: str, group: str) -> str:
    """文章状态、序号和轮转游标按「适配器 + 群」隔离时的作用域键。"""
    return f"{adapter}:{group}"


def action_key(action: str, adapter: str, group: str, message_id: str) -> str:
    """某个消息动作的持久幂等键。没有 message_id 时无法去重，返回空串。"""
    if not message_id:
        return ""
    return f"{action}:{scope_key(adapter, group)}:{message_id}"


# 稿件状态 -----------------------------------------------------------------------------


def _handled_action(key: str) -> str:
    head, sep, _ = key.partition(":")
    return head if sep else "misc"


def _article_number(article: dict) -> int:
    raw = article.get("n", 0)
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _quote_ids(article: dict) -> tuple[str, ...]:
    return tuple(
        str(article.get(field) or "")
        for field in ("message_id", "announce_message_id", "file_message_id")
        if article.get(field)
    )


def _clean_roster(raw) -> dict[str, list[dict[str, str]]]:
    result: dict[str, list[dict[str, str]]] = {}
    if not isinstance(raw, dict):
        return result
    for scope, entries in raw.items():
        if not isinstance(entries, list):
            continue
        cleaned: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in entries:
            if not isinstance(item, dict):
                continue
            qq = str(item.get("qq") or "").strip()
            if not qq or qq in seen:
                continue
            seen.add(qq)
            cleaned.append({"qq": qq, "name": str(item.get("name") or "").strip()})
        result[str(scope)] = cleaned
    return result


class Board:
    """全部稿件的内存状态；``dump_state()`` 与 ``dump_handled()`` 可分开存入 KV。"""

    def __init__(self, state: dict | None = None, handled_state: dict | list | None = None):
        state = state if isinstance(state, dict) else {}
        self.seq: dict[str, int] = {str(k): int(v) for k, v in (state.get("seq") or {}).items()}
        self.cursor: dict[str, int] = {str(k): int(v) for k, v in (state.get("cursor") or {}).items()}
        self.authors: dict[str, list[dict[str, str]]] = _clean_roster(state.get("authors"))
        self.reviewers: dict[str, list[dict[str, str]]] = _clean_roster(state.get("reviewers"))
        self.articles: dict[str, dict] = {}
        for key, value in (state.get("articles") or {}).items():
            if not isinstance(value, dict):
                continue
            article = dict(value)
            adapter = str(article.get("adapter") or "")
            group = str(article.get("group") or "")
            old_scope = str(article.get("scope") or "")
            # v1 的 article 没有 scope，id 还是「群号:编号」。迁移到「适配器:群号」作用域。
            if adapter and not old_scope:
                scope = scope_key(adapter, group)
                article["scope"] = scope
                try:
                    n = int(article.get("n"))
                except (TypeError, ValueError):
                    n = None
                if n is not None:
                    if str(article.get("id") or "") == Board.key(group, n):
                        article["id"] = Board.key(scope, n)
                    self.seq[scope] = max(
                        self.seq.get(scope, 0), n, self.seq.get(group, 0)
                    )
                if scope not in self.cursor and group in self.cursor:
                    self.cursor[scope] = self.cursor[group]
            self.articles[str(article.get("id") or key)] = article
        self._handled: dict[str, OrderedDict[str, float]] = {}
        self._load_handled(state.get("handled"))
        self._load_handled(handled_state)

    def _load_handled(self, raw) -> None:
        if isinstance(raw, list):
            for key in raw:
                if isinstance(key, str) and key:
                    self.mark_handled(key)
        elif isinstance(raw, dict):
            buckets = raw.get("buckets") if isinstance(raw.get("buckets"), dict) else raw
            for items in buckets.values():
                if isinstance(items, list):
                    for key in items:
                        if isinstance(key, str) and key:
                            self.mark_handled(key)
                elif isinstance(items, dict):
                    for key, ts in items.items():
                        if isinstance(key, str) and key:
                            try:
                                stamp_ts = float(ts)
                            except (TypeError, ValueError):
                                stamp_ts = 0.0
                            self.mark_handled(key, stamp_ts)

    @property
    def handled(self) -> list[str]:
        return [key for bucket in self._handled.values() for key in bucket]

    def dump_state(self) -> dict:
        data = {
            "v": STATE_VERSION,
            "articles": self.articles,
            "seq": self.seq,
            "cursor": self.cursor,
        }
        if self.authors:
            data["authors"] = self.authors
        if self.reviewers:
            data["reviewers"] = self.reviewers
        return data

    def dump_handled(self) -> dict:
        return {
            "v": STATE_VERSION,
            "buckets": {action: dict(bucket) for action, bucket in self._handled.items() if bucket},
        }

    def dump(self) -> dict:
        return {**self.dump_state(), "handled": self.handled}

    def snapshot(self) -> tuple:
        """轻量快照，供写库失败时整体回滚内存状态。"""
        return (
            dict(self.seq),
            dict(self.cursor),
            {k: [dict(item) for item in v] for k, v in self.authors.items()},
            {k: [dict(item) for item in v] for k, v in self.reviewers.items()},
            {k: dict(v) for k, v in self.articles.items()},
            {action: OrderedDict(bucket) for action, bucket in self._handled.items()},
        )

    def restore(self, snap: tuple) -> None:
        seq, cursor, authors, reviewers, articles, handled = snap
        self.seq = seq
        self.cursor = cursor
        self.authors = authors
        self.reviewers = reviewers
        self.articles = articles
        self._handled = handled

    @staticmethod
    def _upsert_roster(
        store: dict[str, list[dict[str, str]]],
        scope: str,
        qq: str,
        name: str,
        base: list[tuple[str, str]] | None = None,
    ) -> bool:
        if scope not in store:
            store[scope] = [{"qq": q, "name": n} for q, n in (base or [])]
        entries = store[scope]
        for item in entries:
            if item["qq"] == qq:
                if name and item["name"] != name:
                    item["name"] = name
                    return True
                return False
        entries.append({"qq": qq, "name": name})
        return True

    @staticmethod
    def _remove_roster(
        store: dict[str, list[dict[str, str]]],
        scope: str,
        qq: str,
        base: list[tuple[str, str]] | None = None,
    ) -> bool:
        if scope not in store:
            store[scope] = [{"qq": q, "name": n} for q, n in (base or [])]
        before = len(store[scope])
        store[scope] = [item for item in store[scope] if item["qq"] != qq]
        return len(store[scope]) != before

    def add_author(
        self, scope: str, qq: str, name: str = "", *, base: list[tuple[str, str]] | None = None
    ) -> bool:
        return self._upsert_roster(self.authors, scope, qq, name, base)

    def remove_author(
        self, scope: str, qq: str, *, base: list[tuple[str, str]] | None = None
    ) -> bool:
        return self._remove_roster(self.authors, scope, qq, base)

    def clear_authors(self, scope: str) -> None:
        self.authors[scope] = []

    def add_reviewer(
        self, scope: str, qq: str, name: str = "", *, base: list[tuple[str, str]] | None = None
    ) -> bool:
        return self._upsert_roster(self.reviewers, scope, qq, name, base)

    def remove_reviewer(
        self, scope: str, qq: str, *, base: list[tuple[str, str]] | None = None
    ) -> bool:
        return self._remove_roster(self.reviewers, scope, qq, base)

    def clear_reviewers(self, scope: str) -> None:
        self.reviewers[scope] = []

    @staticmethod
    def key(scope: str, n: int) -> str:
        return f"{scope}:{n}"

    @staticmethod
    def scope_of(article: dict) -> str:
        return str(article.get("scope") or article.get("group") or "")

    def next_number(self, scope: str) -> int:
        self.seq[scope] = self.seq.get(scope, 0) + 1
        return self.seq[scope]

    def add(self, article: dict) -> None:
        self.articles[article["id"]] = article

    def remove(self, article_id: str) -> None:
        self.articles.pop(article_id, None)

    def get(self, article_id: str) -> dict | None:
        return self.articles.get(article_id)

    def of(self, scope: str, statuses: tuple[str, ...] | None = None) -> list[dict]:
        """一个作用域的稿件，按编号从小到大；``statuses`` 为 None 时不过滤状态。"""
        return sorted(
            (
                article
                for article in self.articles.values()
                if self.scope_of(article) == scope
                and (statuses is None or article.get("status") in statuses)
            ),
            key=_article_number,
        )

    def open(self, scope: str) -> list[dict]:
        return self.of(scope, (OPEN,))

    def open_all(self) -> list[dict]:
        return [article for article in self.articles.values() if article.get("status") == OPEN]

    def find_by_message(self, message_id: str, *, scope: str | None = None) -> dict | None:
        if not message_id:
            return None
        return next(
            (
                a
                for a in self.articles.values()
                if a.get("message_id") == message_id
                and (scope is None or self.scope_of(a) == scope)
            ),
            None,
        )

    def find_by_quote(self, message_id: str, *, scope: str | None = None) -> dict | None:
        """按引用目标查找稿件：触发消息、机器人公告消息或关联的群文件消息均可命中。"""
        if not message_id:
            return None
        return next(
            (
                a
                for a in self.articles.values()
                if message_id in _quote_ids(a)
                and (scope is None or self.scope_of(a) == scope)
            ),
            None,
        )

    def used_files(self, scope: str | None = None) -> set[str]:
        return {
            a.get("file_message_id")
            for a in self.articles.values()
            if a.get("file_message_id") and (scope is None or self.scope_of(a) == scope)
        }

    def is_handled(
        self, key: str, *, now_ts: float | None = None, window: float = REPLAY_WINDOW_SECONDS
    ) -> bool:
        if not key:
            return False
        bucket = self._handled.get(_handled_action(key))
        if not bucket or key not in bucket:
            return False
        recorded = bucket[key]
        if now_ts is None or recorded == 0.0:
            return True
        return abs(now_ts - recorded) <= window

    def mark_handled(
        self, key: str, ts: float = 0.0, *, window: float = REPLAY_WINDOW_SECONDS
    ) -> bool:
        """按动作分桶记录一次已处理键；窗内已存在时返回 False，过期复用时刷新时间戳。"""
        if not key:
            return False
        action = _handled_action(key)
        bucket = self._handled.setdefault(action, OrderedDict())
        if key in bucket:
            recorded = bucket[key]
            if ts == 0.0 or recorded == 0.0 or abs(ts - recorded) <= window:
                return False
            bucket[key] = ts
            bucket.move_to_end(key)
            return True
        bucket[key] = ts
        if len(bucket) > HANDLED_LIMIT:
            bucket.popitem(last=False)
        return True

    def peek_forced(self, scope: str, order: list[str], author: str) -> tuple[str, int]:
        """预览下一个不是笔者的人及新游标，不修改状态；无人可选时返回 ``("", 当前游标)``。"""
        if not order:
            return "", self.cursor.get(scope, 0)
        start = self.cursor.get(scope, 0) % len(order)
        for offset in range(len(order)):
            index = (start + offset) % len(order)
            if order[index] != author:
                return order[index], (index + 1) % len(order)
        return "", self.cursor.get(scope, 0)

    def pick_forced(self, scope: str, order: list[str], author: str) -> str:
        """按 ``order`` 轮转，取下一个不是笔者的人；没有人可选时返回空串，游标不动。"""
        qq, next_cursor = self.peek_forced(scope, order, author)
        if qq:
            self.cursor[scope] = next_cursor
        return qq

    def stats(self, scope: str, month: str | None = None) -> dict[str, dict]:
        """每个人在这个作用域（可限定月份）的写稿、审核、完成计数，键是 QQ 号。"""
        rows: dict[str, dict] = {}

        def row(qq: str, name: str) -> dict:
            item = rows.setdefault(qq, {"name": "", "authored": 0, "claimed": 0, "assigned": 0, "done": 0})
            if name:
                item["name"] = name
            return item

        for article in self.of(scope):
            if month and not str(article.get("time") or "").startswith(month):
                continue
            row(str(article.get("author") or ""), str(article.get("author_name") or ""))["authored"] += 1
            reviewer = str(article.get("reviewer") or "")
            if reviewer and article.get("status") in REVIEWED:
                item = row(reviewer, str(article.get("reviewer_name") or ""))
                item["claimed" if article.get("via") == VIA_CLAIM else "assigned"] += 1
                if article.get("status") == DONE:
                    item["done"] += 1
        return rows
