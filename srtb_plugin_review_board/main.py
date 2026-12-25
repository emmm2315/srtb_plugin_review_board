"""ShiritaiBot 插件：稿件审核的认领、超时指派与计数。

唤醒式设计：只有以触发词（默认「@审核」）开头的消息才登记稿件。修改稿、闲聊和普通的
@全体成员一概不碰；也不解析任何文件内容，文件名只用来当标题。
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from shiritaibot.api import (
    Context,
    MessageEvent,
    MessageType,
    Platform,
    Plugin,
    PluginSettings,
    hook,
)

from . import core

QQ_NUMBER = re.compile(r"^[1-9]\d{4,11}$")
EXACT_TARGET_QQ = re.compile(r"^@?([1-9]\d{4,11})$")
SEEN_LIMIT = 2000
RECENT_LIMIT = 300
NAMES_LIMIT = 2000
MEMBERS_LIMIT = 2000
# 笔者先发触发词、随后才发群文件时，这么久之内到的文件算同一篇稿件。
LATE_ATTACH_SECONDS = 300
MEMBER_CACHE_SECONDS = 600
LOOKUP_TIMEOUT = 5
LLM_FILTER_TIMEOUT = 8
STATS_LIMIT = 30
TODO_LIMIT = 30
# 重启前已经超时的稿件等协议端连上再指派。
STARTUP_GRACE = 8
DISCONNECTED_RETRY_SECONDS = 30
MAX_DISCONNECTED_RETRIES = 3

LIST_ACTIONS = {"", "列表", "list", "查看", "ls"}
ADD_ACTIONS = {"添加", "add", "+", "新增"}
REMOVE_ACTIONS = {"删除", "remove", "del", "rm", "-"}
CLEAR_ACTIONS = {"清空", "clear", "reset"}


def _is_group_id(group: str) -> bool:
    return bool(group) and group.isascii() and group.isdecimal()


def _event_ts(event: MessageEvent, now: datetime) -> float:
    raw_time = event.raw.get("time") if isinstance(event.raw, dict) else None
    if isinstance(raw_time, (int, float)) and not isinstance(raw_time, bool) and raw_time > 0:
        return float(raw_time)
    return now.timestamp()


def _cache_put(cache: OrderedDict, key, value, limit: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


def _cache_get(cache: OrderedDict, key):
    if key in cache:
        cache.move_to_end(key)
        return cache[key]
    return None


class ReviewBoard(Plugin):
    def __init__(self, context: Context, config: PluginSettings):
        super().__init__(context, config)
        self._board = core.Board()
        self._zone = timezone.utc
        self._lock = asyncio.Lock()
        self._tasks: dict[str, asyncio.Task] = {}
        # 未唤醒的群消息框架不去重，这里按 (适配器, message_id) 自己去一遍。
        self._seen: deque[str] = deque()
        self._seen_keys: set[str] = set()
        # 最近发过的群文件，登记稿件时用来找标题。
        self._recent: deque[dict] = deque(maxlen=RECENT_LIMIT)
        self._names: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._members: OrderedDict[tuple[str, str, str], tuple[float, str, str]] = OrderedDict()

    # ------------------------------------------------------------------ 生命周期

    async def initialize(self) -> None:
        zone = str(self.config.get("timezone") or "Asia/Shanghai").strip()
        try:
            self._zone = ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            self.logger.warning(self.t("logBadTimezone", zone=zone))
        state = await self.get_kv_data("state", None)
        handled = await self.get_kv_data("handled", None)
        self._board = core.Board(state, handled)
        self._validate_config()
        enabled_open = [article for article in self._board.open_all() if self._enabled(article["group"])]
        self.logger.log(self.t("logStarted", open=len(enabled_open)))
        # 重载或重启前挂起的认领时限接着计时（跳过已禁用的群）。
        for article in enabled_open:
            self._schedule(article["id"], STARTUP_GRACE)

    def _validate_config(self) -> None:
        for group in self._words("groups"):
            if not _is_group_id(group):
                self.logger.warning(self.t("logInvalidGroup", group=group))
        if not self._words("trigger_words"):
            self.logger.warning(self.t("logNoTrigger"))
        raw_claim_words = self._words("claim_words")
        if raw_claim_words and not any(core.claim_key(word) for word in raw_claim_words):
            self.logger.warning(self.t("logInvalidClaimWords"))
        for admin_qq in self._words("admins"):
            if not QQ_NUMBER.match(admin_qq):
                self.logger.warning(self.t("logInvalidAdmin", qq=admin_qq))
        seen_authors: set[str] = set()
        for entry in self.config.get("authors") or []:
            qq = str(entry.get("qq") or "").strip() if isinstance(entry, dict) else ""
            if not qq:
                continue
            if not QQ_NUMBER.match(qq):
                self.logger.warning(self.t("logInvalidAuthor", qq=qq))
            elif qq in seen_authors:
                self.logger.warning(self.t("logDuplicateAuthor", qq=qq))
            else:
                seen_authors.add(qq)
        seen_reviewers: set[str] = set()
        for entry in self.config.get("reviewers") or []:
            qq = str(entry.get("qq") or "").strip() if isinstance(entry, dict) else ""
            if not qq:
                continue
            if not QQ_NUMBER.match(qq):
                self.logger.warning(self.t("logInvalidReviewer", qq=qq))
            elif qq in seen_reviewers:
                self.logger.warning(self.t("logDuplicateReviewer", qq=qq))
            else:
                seen_reviewers.add(qq)

    async def terminate(self) -> None:
        tasks, self._tasks = list(self._tasks.values()), {}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _commit(self, snap: tuple, *, state: bool = False, handled: bool = False) -> None:
        """持久化变更；写库失败时从 ``snap`` 整体回滚内存状态。"""
        if not state and not handled:
            return
        if state:
            try:
                await self.put_kv_data("state", self._board.dump_state())
            except Exception:
                self._board.restore(snap)
                raise
        if handled:
            try:
                await self.put_kv_data("handled", self._board.dump_handled())
            except Exception as error:  # noqa: BLE001 - state 已落盘时不误回滚
                if not state:
                    self._board.restore(snap)
                    raise
                self.logger.warning(self.t("logHandledSaveFailed", error=type(error).__name__))

    # ------------------------------------------------------------------ 配置与成员

    def _words(self, key: str) -> list[str]:
        return [str(word).strip() for word in self.config.get(key) or [] if str(word).strip()]

    def _claim_words(self) -> list[str]:
        # 提示文案和实际匹配必须使用同一份词表：留空或全是标点时都回退到「认领」。
        return [word for word in self._words("claim_words") if core.claim_key(word)] or ["认领"]

    def _claim_word(self) -> str:
        return self._claim_words()[0]

    def _admins(self) -> set[str]:
        return {qq for qq in self._words("admins") if QQ_NUMBER.match(qq)}

    def _config_people(self, key: str) -> list[tuple[str, str]]:
        """从配置里读取 [(QQ, 称呼)]；无效或重复的 QQ 自动忽略。"""
        result = []
        seen: set[str] = set()
        for entry in self.config.get(key) or []:
            if isinstance(entry, dict):
                qq = str(entry.get("qq") or "").strip()
                if QQ_NUMBER.match(qq) and qq not in seen:
                    seen.add(qq)
                    result.append((qq, str(entry.get("name") or "").strip()))
        return result

    def _authors(self, scope: str = "") -> list[tuple[str, str]]:
        """本群生效的文章作者名单 [(QQ, 称呼)]；群内自定义后覆盖全局配置。"""
        if scope and scope in self._board.authors:
            return [(item["qq"], item.get("name", "")) for item in self._board.authors[scope]]
        return self._config_people("authors")

    def _reviewers(self, scope: str = "") -> list[tuple[str, str]]:
        """本群生效的强制审核顺序 [(QQ, 称呼)]；群内自定义后覆盖全局配置。"""
        if scope and scope in self._board.reviewers:
            return [(item["qq"], item.get("name", "")) for item in self._board.reviewers[scope]]
        return self._config_people("reviewers")

    def _reviewer_map(self, scope: str = "") -> dict[str, str]:
        return dict(self._reviewers(scope))

    def _person_map(self, scope: str = "") -> dict[str, str]:
        """合并作者和审核员的自定义称呼（审核员优先，非空才覆盖）。"""
        names: dict[str, str] = {}
        for qq, name in self._authors(scope):
            if name:
                names[qq] = name
        for qq, name in self._reviewers(scope):
            if name:
                names[qq] = name
        return names

    def _doc_extensions(self) -> list[str]:
        raw = self.config.get("auto_file_extensions")
        if raw is None:
            return list(core.DEFAULT_DOC_EXTENSIONS)
        return [str(item).strip() for item in raw if str(item).strip()]

    def _minutes(self, key: str) -> int:
        return max(1, int(self.config.get(key) or 0))

    def _enabled(self, group: str) -> bool:
        groups = {str(item).strip() for item in self.config.get("groups") or [] if str(item).strip()}
        return not groups or group in groups

    @staticmethod
    def _scope(adapter: str, group: str) -> str:
        return core.scope_key(adapter, group)

    def _name(
        self, adapter: str, group: str, qq: str, fallback: str = "", reviewers: dict[str, str] | None = None
    ) -> str:
        """显示名：配置/名单里的称呼 > 群里见过的名片 > 调用方给的名字 > QQ 号。"""
        scope = self._scope(adapter, group)
        configured = (self._person_map(scope) if reviewers is None else reviewers).get(qq, "")
        return configured or _cache_get(self._names, (adapter, group, qq)) or fallback or qq

    async def _display(self, adapter: str, group: str, qq: str) -> str:
        """还没见过这个名字时向协议端问一次群名片。"""
        name = self._name(adapter, group, qq)
        if name == qq:
            name, _ = await self._member(adapter, group, qq)
            if name:
                _cache_put(self._names, (adapter, group, qq), name, NAMES_LIMIT)
        return name or qq

    async def _member(self, adapter: str, group: str, qq: str) -> tuple[str, str]:
        """(群名片或昵称, 角色)。结果缓存 10 分钟，查询失败 1 分钟后可以重试。"""
        key = (adapter, group, qq)
        cached = _cache_get(self._members, key)
        if cached and cached[0] > time.monotonic():
            return cached[1], cached[2]
        name = role = ""
        platform = self.context.get_platform(adapter)
        if platform is not None and _is_group_id(group) and QQ_NUMBER.match(qq):
            try:
                async with asyncio.timeout(LOOKUP_TIMEOUT):
                    data = await platform.call(
                        "get_group_member_info", {"group_id": int(group), "user_id": int(qq)}
                    )
                if isinstance(data, dict):
                    name = str(data.get("card") or data.get("nickname") or "")
                    role = str(data.get("role") or "")
            except Exception as error:  # noqa: BLE001 - 查不到成员按无权限处理
                self.logger.debug(self.t("logMemberLookup", error=type(error).__name__))
        ttl = MEMBER_CACHE_SECONDS if name or role else 60
        _cache_put(self._members, key, (time.monotonic() + ttl, name, role), MEMBERS_LIMIT)
        return name, role

    def _is_bot_admin(self, event: MessageEvent) -> bool:
        return bool(event.is_owner or (event.sender_id and event.sender_id in self._admins()))

    async def _is_admin(self, event: MessageEvent) -> bool:
        """机器人主人、配置的机器人管理员、群主或群管理员返回 True（必须在锁外调用）。"""
        if self._is_bot_admin(event):
            return True
        if not event.sender_id:
            return False
        _, role = await self._member(event.adapter, event.group_id, event.sender_id)
        return role in ("admin", "owner")

    @staticmethod
    def _may_sync(
        event: MessageEvent,
        article: dict,
        is_admin: bool,
        *,
        author: bool = False,
        reviewer: bool = False,
        target: str = "",
    ) -> bool:
        """机器人主人、群主 / 管理员总是可以；其他人看是不是笔者、当前审核人或 ``target`` 本人。"""
        if is_admin or event.is_owner:
            return True
        sender = event.sender_id
        return bool(
            sender
            and (
                (author and sender == article.get("author"))
                or (reviewer and sender == article.get("reviewer"))
                or (target and sender == target)
            )
        )

    # ------------------------------------------------------------------ 消息监听

    @hook.message_type(MessageType.GROUP)
    @hook.platform(Platform.QQ)
    async def on_message(self, event: MessageEvent):
        if event.platform != "qq" or not self._enabled(event.group_id):
            return
        if not self._fresh(event.adapter, event.group_id, event.message_id):
            event.stop_event()
            return
        if event.sender_name:
            _cache_put(self._names, (event.adapter, event.group_id, event.sender_id), event.sender_name, NAMES_LIMIT)
        now = core.now(self._zone)
        file = core.attachment(event.segments)
        words = self._words("trigger_words")
        trigger = core.match_trigger(event.text, words, False)
        if not trigger and self._mentions_bot(event):
            trigger = core.match_trigger(event.text, words, True)
        if trigger:
            await self._submit(event, trigger, file, now)
            event.stop_event()
            return
        if file:
            if await self._handle_file(event, file, now):
                event.stop_event()
                return
        is_claim, claim_n = core.parse_claim(event.text, self._claim_words())
        if is_claim and await self._claim(event, now, target_n=claim_n):
            event.stop_event()

    def _fresh(self, adapter: str, group: str, message_id: str) -> bool:
        if not message_id:
            return True
        key = f"{adapter}:{group}:{message_id}"
        if key in self._seen_keys:
            return False
        self._seen.append(key)
        self._seen_keys.add(key)
        while len(self._seen) > SEEN_LIMIT:
            self._seen_keys.discard(self._seen.popleft())
        return True

    def _mentions_bot(self, event: MessageEvent) -> bool:
        self_id = str(getattr(self.context.get_platform(event.adapter), "self_id", "") or "")
        return core.leading_mentions_bot(event.segments, self_id)

    def _build_article(
        self,
        event: MessageEvent,
        scope: str,
        n: int,
        trigger: str,
        file: dict | None,
        now: datetime,
        minutes: int,
        *,
        author: str = "",
        author_name: str = "",
        title_override: str = "",
        auto_dispatched: bool = False,
    ) -> dict:
        typed = title_override.strip()[:core.TITLE_MAX] if title_override else (
            core.title_from_text(event.text, trigger) if trigger else ""
        )
        extracted = core.file_title(file["name"]) if file else ""
        if typed:
            title, title_from = typed, "text"
        elif extracted:
            title, title_from = extracted, "file"
        else:
            title, title_from = self.t("unnamed"), "none"
        author_qq = author or event.sender_id
        resolved_author_name = author_name or self._name(
            event.adapter,
            event.group_id,
            author_qq,
            event.sender_name if author_qq == event.sender_id else "",
        )
        return {
            "id": core.Board.key(scope, n),
            "scope": scope,
            "n": n,
            "group": event.group_id,
            "adapter": event.adapter,
            "session": event.session,
            "author": author_qq,
            "author_name": resolved_author_name,
            "title": title,
            "title_from": title_from,
            "source": "file" if file else "text",
            "file_name": file["name"] if file else "",
            "file_message_id": file["message_id"] if file else "",
            "message_id": event.message_id,
            "time": core.stamp(now),
            "deadline": core.stamp(now + timedelta(minutes=minutes)),
            "status": core.OPEN,
            "via": "",
            "reviewer": "",
            "reviewer_name": "",
            "reviewed_at": "",
            "done_at": "",
            "auto_dispatched": auto_dispatched,
        }

    async def _submit(self, event: MessageEvent, trigger: str, file_name: str, now: datetime) -> None:
        scope = self._scope(event.adapter, event.group_id)
        msg_ts = _event_ts(event, now)
        event_key = core.action_key("submit", event.adapter, event.group_id, event.message_id)
        file_key = core.action_key("file", event.adapter, event.group_id, event.message_id) if file_name else ""
        word = core.revision_word(event.text, self._words("revision_words"), trigger=trigger)
        body_after_trigger = event.text.strip()[len(trigger):] if trigger else event.text
        fwd = (
            ""
            if word
            else core.forward_reason(body_after_trigger, file_name, event.segments, self._words("forward_keywords"))
        )
        minutes = self._minutes("claim_minutes")
        article = None
        async with self._lock:
            if event_key and self._board.is_handled(event_key, now_ts=msg_ts):
                return
            existing = self._board.find_by_message(event.message_id, scope=scope)
            if existing is not None and core.within_replay_window(existing["time"], msg_ts):
                snap = self._board.snapshot()
                if self._board.mark_handled(event_key, msg_ts):
                    await self._commit(snap, handled=True)
                return
            snap = self._board.snapshot()
            submit_added = self._board.mark_handled(event_key, msg_ts)
            if word or fwd:
                # 修改稿或转发内容被跳过的结论持久记录，但绝不把附带文件放进 _recent，以免污染后续新稿。
                await self._commit(snap, handled=submit_added)
            else:
                new_recent = (
                    {
                        "scope": scope,
                        "group": event.group_id,
                        "user": event.sender_id,
                        "message_id": event.message_id,
                        "name": file_name,
                        "time": now,
                    }
                    if file_name
                    else None
                )
                file = new_recent if new_recent is not None else self._recent_file(event, now, scope)
                file_added = self._board.mark_handled(file_key, msg_ts) if file_name else False
                n = self._board.next_number(scope)
                article = self._build_article(event, scope, n, trigger, file, now, minutes)
                self._board.add(article)
                await self._commit(snap, state=True, handled=submit_added or file_added)
                if new_recent is not None:
                    self._recent.append(new_recent)
        if word:
            self.logger.log(self.t("logRevision", name=event.get_sender_name(), word=word))
            await event.send(self.t("revisionSkipped", word=word))
            return
        if fwd:
            reason_text = self._format_forward_reason(fwd)
            self.logger.log(self.t("logForwardSkipped", name=event.get_sender_name(), reason=reason_text))
            await event.send(self.t("forwardSkipped", reason=reason_text))
            return
        assert article is not None
        self._schedule(article["id"])
        self.logger.log(self.t("logSubmitted", n=article["n"], title=article["title"], name=article["author_name"]))
        # 没有可指派的审核人时，公告里不提指派。
        template = (
            "submitAnnounce"
            if [qq for qq, _ in self._reviewers(scope) if qq != event.sender_id]
            else "submitAnnounceFree"
        )
        await event.send(
            self.t(
                template,
                n=article["n"],
                title=article["title"],
                author=article["author_name"],
                claim=self._claim_word(),
                minutes=minutes,
            )
        )

    def _format_forward_reason(self, reason: str) -> str:
        if reason == "forward_segment":
            return self.t("forwardReasonSegment")
        if reason == "url":
            return self.t("forwardReasonUrl")
        return reason

    def _recent_file(
        self, event: MessageEvent, now: datetime, scope: str, *, author: str = ""
    ) -> dict | None:
        """往前 ``attach_minutes`` 内笔者发的最后一个群文件；已经用在别的稿件上的不重复用。"""
        target_user = author or event.sender_id
        used = self._board.used_files(scope)
        window = timedelta(minutes=self._minutes("attach_minutes"))
        for entry in reversed(self._recent):
            if entry["scope"] != scope or entry["user"] != target_user:
                continue
            if now - entry["time"] > window:
                break  # _recent 按时间顺序排列，再往前的都超出窗口
            if entry["message_id"] not in used:
                return entry
        return None

    def _recent_by_message(self, scope: str, message_id: str) -> dict | None:
        if not message_id:
            return None
        used = self._board.used_files(scope)
        for entry in reversed(self._recent):
            if entry["scope"] == scope and entry["message_id"] == message_id:
                return None if entry["message_id"] in used else entry
        return None

    async def _llm_is_review_article(
        self, file_name: str, text: str, author_name: str
    ) -> tuple[bool, str]:
        """用 Bot 轻模型辅助区分待审核原创稿件和转发/资料/通知。不可用时默认放行。"""
        if not self.config.get("llm_filter", True):
            return True, ""
        llm_generate = getattr(self.context, "llm_generate", None)
        if llm_generate is None:
            return True, ""
        system = (
            "你是编辑部审稿助手。判断群里发送的文件/附言是否是「需要审核的原创/待审稿件」，"
            "还是「转发文章、转载、外部链接、通知公告、空白模板、参考资料或非审稿内容」。"
            "只输出一行 JSON：{\"review\": true 或 false, \"reason\": \"简短原因\"}。"
            "不确定时默认输出 {\"review\": true, \"reason\": \"uncertain\"}。"
        )
        prompt = f"发送者：{author_name}\n文件名：{file_name}\n附言：{text.strip() or '（无）'}"
        try:
            async with asyncio.timeout(LLM_FILTER_TIMEOUT):
                raw = await llm_generate(prompt, system=system, route="light")
        except Exception as error:  # noqa: BLE001 - 模型不可用或超时时降级为规则判定
            self.logger.debug(self.t("logLlmFilterFallback", error=type(error).__name__))
            return True, ""
        content = str(raw or "").strip()
        if not content:
            return True, ""
        try:
            start = content.find("{")
            end = content.rfind("}")
            if start != -1 and end > start:
                parsed = json.loads(content[start : end + 1])
                if isinstance(parsed, dict) and isinstance(parsed.get("review"), bool):
                    return parsed["review"], str(parsed.get("reason") or "").strip()
        except (ValueError, TypeError):
            pass
        upper = content.upper()
        if upper.startswith(("SKIP", "FALSE", "NO")):
            return False, content[:40]
        return True, ""

    async def _handle_file(self, event: MessageEvent, file: str, now: datetime) -> bool:
        """处理群文件：先补关联已有稿件，再按配置执行自动比对与派发。返回 True 表示已拦截事件。"""
        scope = self._scope(event.adapter, event.group_id)
        msg_ts = _event_ts(event, now)
        event_key = core.action_key("file", event.adapter, event.group_id, event.message_id)
        recent_entry = {
            "scope": scope,
            "group": event.group_id,
            "user": event.sender_id,
            "message_id": event.message_id,
            "name": file,
            "time": now,
        }
        matched_reply = ""
        needs_llm = False
        author_name = self._name(event.adapter, event.group_id, event.sender_id, event.sender_name)
        async with self._lock:
            if event_key and self._board.is_handled(event_key, now_ts=msg_ts):
                return False
            snap = self._board.snapshot()
            handled_added = self._board.mark_handled(event_key, msg_ts)
            if self._attach_late(scope, event, file, now):
                await self._commit(snap, state=True, handled=handled_added)
                self._recent.append(recent_entry)
                return False
            if not self.config.get("auto_file_dispatch", True):
                await self._commit(snap, handled=handled_added)
                self._recent.append(recent_entry)
                return False
            if not core.is_doc_file(file, self._doc_extensions()):
                await self._commit(snap, handled=handled_added)
                self._recent.append(recent_entry)
                return False
            authors = self._authors(scope)
            if authors and event.sender_id not in {qq for qq, _ in authors}:
                await self._commit(snap, handled=handled_added)
                self._recent.append(recent_entry)
                return False
            fwd = core.forward_reason(event.text, file, event.segments, self._words("forward_keywords"))
            if fwd:
                await self._commit(snap, handled=handled_added)
                self._recent.append(recent_entry)
                self.logger.log(
                    self.t(
                        "logForwardSkipped",
                        name=event.get_sender_name(),
                        reason=self._format_forward_reason(fwd),
                    )
                )
                return False
            matched, _match_reason = core.match_existing_article(
                self._board.of(scope), file, author=event.sender_id
            )
            if matched is not None:
                revisions = list(matched.get("revisions") or [])
                if file not in revisions and file != matched.get("file_name"):
                    revisions.append(file)
                matched["revisions"] = revisions
                matched["latest_file_name"] = file
                await self._commit(snap, state=True, handled=handled_added)
                self._recent.append(recent_entry)
                matched_reply = self.t(
                    "autoFileMatched",
                    file=file,
                    n=matched["n"],
                    title=matched["title"],
                )
                self.logger.log(
                    self.t("logAutoMatched", file=file, n=matched["n"], title=matched["title"])
                )
            else:
                rev_word = core.revision_word(file, self._words("revision_words")) or core.revision_word(
                    event.text, self._words("revision_words")
                )
                if rev_word:
                    await self._commit(snap, handled=handled_added)
                    self._recent.append(recent_entry)
                    self.logger.log(
                        self.t("logAutoRevisionSkipped", file=file, word=rev_word)
                    )
                    return False
                if self.config.get("llm_filter", True):
                    # 释放锁后再调用轻模型，暂不写 handled，待模型结果回来后落盘。
                    self._board.restore(snap)
                    needs_llm = True
                else:
                    article = self._create_auto_article(event, scope, recent_entry, now)
                    await self._commit(snap, state=True, handled=handled_added)
                    self._recent.append(recent_entry)
        if matched_reply:
            await event.send(matched_reply)
            return True
        if needs_llm:
            is_review, reason = await self._llm_is_review_article(file, event.text, author_name)
            article = None
            async with self._lock:
                if event_key and self._board.is_handled(event_key, now_ts=msg_ts):
                    return False
                snap = self._board.snapshot()
                handled_added = self._board.mark_handled(event_key, msg_ts)
                if not is_review:
                    await self._commit(snap, handled=handled_added)
                    self._recent.append(recent_entry)
                    self.logger.log(
                        self.t("logLlmSkipped", file=file, reason=reason or "non-review")
                    )
                    return False
                matched, _ = core.match_existing_article(
                    self._board.of(scope), file, author=event.sender_id
                )
                if matched is not None:
                    revisions = list(matched.get("revisions") or [])
                    if file not in revisions and file != matched.get("file_name"):
                        revisions.append(file)
                    matched["revisions"] = revisions
                    matched["latest_file_name"] = file
                    await self._commit(snap, state=True, handled=handled_added)
                    self._recent.append(recent_entry)
                    matched_reply = self.t(
                        "autoFileMatched",
                        file=file,
                        n=matched["n"],
                        title=matched["title"],
                    )
                else:
                    article = self._create_auto_article(event, scope, recent_entry, now)
                    await self._commit(snap, state=True, handled=handled_added)
                    self._recent.append(recent_entry)
            if matched_reply:
                await event.send(matched_reply)
                return True
        if article is None:
            return False
        minutes = self._minutes("claim_minutes")
        self._schedule(article["id"])
        self.logger.log(
            self.t(
                "logAutoSubmitted",
                n=article["n"],
                title=article["title"],
                name=article["author_name"],
                file=file,
            )
        )
        template = (
            "autoSubmitAnnounce"
            if [qq for qq, _ in self._reviewers(scope) if qq != event.sender_id]
            else "autoSubmitAnnounceFree"
        )
        await event.send(
            self.t(
                template,
                n=article["n"],
                title=article["title"],
                author=article["author_name"],
                claim=self._claim_word(),
                minutes=minutes,
            )
        )
        return True

    def _create_auto_article(
        self, event: MessageEvent, scope: str, file_entry: dict, now: datetime
    ) -> dict:
        minutes = self._minutes("claim_minutes")
        n = self._board.next_number(scope)
        article = self._build_article(
            event, scope, n, "", file_entry, now, minutes, auto_dispatched=True
        )
        self._board.add(article)
        return article

    def _attach_late(self, scope: str, event: MessageEvent, file: str, now: datetime) -> bool:
        cutoff = now - timedelta(seconds=LATE_ATTACH_SECONDS)
        # 兼容升级前没有 file_message_id 占用标记的旧状态：同一 message_id 不能补两篇。
        if event.message_id and event.message_id in self._board.used_files(scope):
            return False
        for article in reversed(self._board.of(scope, core.ACTIVE)):
            if core.parse(article["time"]) < cutoff:
                break
            if article["author"] != event.sender_id or article["file_name"]:
                continue
            article["file_name"] = file
            article["file_message_id"] = event.message_id
            article["source"] = "file"
            if article.get("title_from") == "none":  # 触发时没写标题，现在用文件名补上
                file_title = core.file_title(file)
                if file_title:
                    article["title"] = file_title
                    article["title_from"] = "file"
            return True
        return False

    async def _lookup_quote(self, adapter: str, quote_id: str) -> tuple[int, str, list[str]]:
        """向协议端查询被引用消息的内容，用于识别引用机器人公告/提醒或未记录的群文件。"""
        if not quote_id or not quote_id.lstrip("-").isdecimal():
            return 0, "", []
        platform = self.context.get_platform(adapter)
        if platform is None:
            return 0, "", []
        try:
            async with asyncio.timeout(LOOKUP_TIMEOUT):
                data = await platform.call("get_msg", {"message_id": int(quote_id)})
        except Exception:  # noqa: BLE001 - 协议端不支持或消息过期时静默降级
            return 0, "", []
        return core.extract_quote_hints(data)

    @staticmethod
    def _match_article_by_hints(
        articles: list[dict], number: int, file_name: str, titles: list[str]
    ) -> dict | None:
        if number > 0:
            found = next((a for a in articles if a.get("n") == number), None)
            if found is not None:
                return found
        if file_name:
            found, _ = core.match_existing_article(articles, file_name)
            if found is not None:
                return found
        for title in titles:
            norm = core.normalize_title(title)
            if not norm:
                continue
            for article in reversed(articles):
                if core.normalize_title(str(article.get("title") or "")) == norm:
                    return article
        return None

    async def _claim(self, event: MessageEvent, now: datetime, *, target_n: int = 0) -> bool:
        """处理认领。群里没有待认领的稿件时（除引用/指定已认领或已完成稿件外）返回 False 且不写库。"""
        quote = core.quoted_message(event.segments)
        scope = self._scope(event.adapter, event.group_id)
        msg_ts = _event_ts(event, now)
        event_key = core.action_key("claim", event.adapter, event.group_id, event.message_id)
        needs_quote_lookup = False
        async with self._lock:
            if event_key and self._board.is_handled(event_key, now_ts=msg_ts):
                return True
            if quote and not target_n:
                direct = self._board.find_by_quote(quote, scope=scope)
                if direct is None:
                    needs_quote_lookup = True
        quote_hints = await self._lookup_quote(event.adapter, quote) if needs_quote_lookup else (0, "", [])

        claimed_id = ""
        reply = ""
        async with self._lock:
            if event_key and self._board.is_handled(event_key, now_ts=msg_ts):
                return True
            all_articles = self._board.of(scope)
            opens = self._board.open(scope)
            if not opens:
                # 即使没有待认领稿件，指定编号或引用已认领 / 已完成的稿件时仍提示当前状态。
                existing = None
                if target_n:
                    existing = next((a for a in all_articles if a.get("n") == target_n), None)
                elif quote:
                    existing = self._board.find_by_quote(quote, scope=scope) or self._match_article_by_hints(
                        all_articles, *quote_hints
                    )
                reply = self._quote_status(existing)
                if not reply:
                    if target_n:
                        reply = self.t("notFound", n=target_n)
                    else:
                        return False
            else:
                snap = self._board.snapshot()
                handled_added = self._board.mark_handled(event_key, msg_ts)
                article = None
                if target_n:
                    article = next((a for a in opens if a.get("n") == target_n), None)
                    if article is None:
                        existing = next((a for a in all_articles if a.get("n") == target_n), None)
                        reply = self._quote_status(existing) or self.t("notFound", n=target_n)
                elif quote:
                    article = next(
                        (
                            a
                            for a in opens
                            if quote in (a.get("message_id"), a.get("announce_message_id"), a.get("file_message_id"))
                        ),
                        None,
                    )
                    if article is None:
                        article = self._match_article_by_hints(opens, *quote_hints)
                    if article is None:
                        existing = self._board.find_by_quote(quote, scope=scope) or self._match_article_by_hints(
                            all_articles, *quote_hints
                        )
                        reply = self._quote_status(existing) or self.t("quotedNotOpen")
                else:
                    article = opens[-1]
                if article is not None and article["author"] == event.sender_id:
                    reply = self.t("selfClaim")
                    await self._commit(snap, handled=handled_added)
                elif article is not None:
                    name = self._name(event.adapter, event.group_id, event.sender_id, event.sender_name)
                    self._review(article, event.sender_id, name, core.CLAIMED, core.VIA_CLAIM, now)
                    await self._commit(snap, state=True, handled=handled_added)
                    claimed_id = article["id"]
                    reply = self.t("claimed", n=article["n"], title=article["title"], reviewer=name)
                    self.logger.log(self.t("logClaimed", n=article["n"], reviewer=name))
                else:
                    await self._commit(snap, handled=handled_added)
        if claimed_id:
            self._cancel(claimed_id)
        await event.send(reply)
        return True

    def _quote_status(self, existing: dict | None) -> str:
        """给已存在的稿件生成认领状态提示；不是已完成/已认领/已指派时返回空串。"""
        if existing is None:
            return ""
        if existing.get("status") == core.DONE:
            return self.t("quotedDone", n=existing["n"], title=existing["title"])
        if existing.get("status") in (core.CLAIMED, core.ASSIGNED):
            scope = core.Board.scope_of(existing)
            reviewer = (
                self._person_map(scope).get(str(existing.get("reviewer") or ""))
                or existing.get("reviewer_name")
                or existing.get("reviewer")
            )
            how = self.t("howClaimed" if existing.get("via") == core.VIA_CLAIM else "howAssigned")
            return self.t(
                "quotedTaken",
                n=existing["n"],
                title=existing["title"],
                reviewer=reviewer,
                how=how,
            )
        return ""

    @staticmethod
    def _review(article: dict, qq: str, name: str, status: str, via: str, now: datetime) -> None:
        article.update(
            reviewer=qq, reviewer_name=name, status=status, via=via, reviewed_at=core.stamp(now)
        )

    # ------------------------------------------------------------------ 超时指派

    def _schedule(self, article_id: str, grace: float = 0.0) -> None:
        self._cancel(article_id)
        task = asyncio.create_task(self._deadline(article_id, grace), name=f"review-board:{article_id}")
        self._tasks[article_id] = task

    def _cancel(self, article_id: str) -> None:
        task = self._tasks.pop(article_id, None)
        if task is not None:
            task.cancel()

    async def _deadline(self, article_id: str, grace: float) -> None:
        try:
            attempt = 0
            delay = grace
            while True:
                article = self._board.get(article_id)
                left = (
                    core.remaining(article["deadline"], core.now(self._zone)).total_seconds()
                    if article
                    else 0.0
                )
                await asyncio.sleep(max(delay, left))
                retry = await self._assign(article_id, attempt=attempt)
                if retry is None:
                    return
                attempt += 1
                delay = retry
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - 指派失败不能让任务悄悄死掉
            self.logger.error(self.t("logAssignFailed", error=type(error).__name__), exc=error)
        finally:
            if self._tasks.get(article_id) is asyncio.current_task():
                self._tasks.pop(article_id, None)

    async def _assign(self, article_id: str, attempt: int = 0) -> float | None:
        """执行一次超时指派；若协议端暂未重连则返回建议重试秒数，否则返回 None。"""
        async with self._lock:
            article = self._board.get(article_id)
            if article is None or article["status"] != core.OPEN or not self._enabled(article["group"]):
                return None
            adapter, group, author = article["adapter"], article["group"], article["author"]
            scope = article.get("scope") or self._scope(adapter, group)
            snapshot = dict(article)
        platform = self.context.get_platform(adapter)
        if (
            platform is not None
            and getattr(platform, "status", "connected") != "connected"
            and attempt < MAX_DISCONNECTED_RETRIES
        ):
            self.logger.debug(self.t("logAssignDeferred", n=snapshot["n"], attempt=attempt + 1))
            return DISCONNECTED_RETRY_SECONDS

        qq = name = text = ""
        minutes = self._minutes("claim_minutes")
        max_rounds = max(3, len(self._reviewers(scope)) + 1)
        for round_index in range(max_rounds):
            async with self._lock:
                article = self._board.get(article_id)
                if article is None or article["status"] != core.OPEN or not self._enabled(article["group"]):
                    return None
                candidate_qq, _ = self._board.peek_forced(
                    scope, [item[0] for item in self._reviewers(scope)], author
                )
                if not candidate_qq:
                    text = self._nobody_text(article, minutes)
                    snapshot = dict(article)
                    break
            candidate_name = await self._display(adapter, group, candidate_qq)
            async with self._lock:
                article = self._board.get(article_id)
                if article is None or article["status"] != core.OPEN or not self._enabled(article["group"]):
                    return None
                actual_qq, next_cursor = self._board.peek_forced(
                    scope, [item[0] for item in self._reviewers(scope)], author
                )
                if not actual_qq:
                    text = self._nobody_text(article, minutes)
                    snapshot = dict(article)
                    break
                if actual_qq != candidate_qq and round_index < max_rounds - 1:
                    continue
                qq = actual_qq
                name = candidate_name if actual_qq == candidate_qq else self._name(adapter, group, actual_qq)
                snap = self._board.snapshot()
                self._board.cursor[scope] = next_cursor
                self._review(article, qq, name, core.ASSIGNED, core.VIA_ASSIGN, core.now(self._zone))
                await self._commit(snap, state=True)
                snapshot = dict(article)
                text = self.t(
                    "forced",
                    n=snapshot["n"],
                    title=snapshot["title"],
                    author=snapshot["author_name"],
                    minutes=minutes,
                )
                self.logger.log(self.t("logAssigned", n=snapshot["n"], reviewer=name))
                break
        if text:
            await self._say(snapshot, text, qq, name)
        return None

    def _nobody_text(self, article: dict, minutes: int) -> str:
        self.logger.warning(self.t("logNobody", n=article["n"]))
        return self.t(
            "nobodyToAssign",
            n=article["n"],
            title=article["title"],
            minutes=minutes,
            claim=self._claim_word(),
        )

    async def _say(self, article: dict, text: str, qq: str = "", name: str = "") -> None:
        """往群里发通知；给了 qq 时先真 @ 这个人（插件的普通回复只是纯文本）。"""
        platform = self.context.get_platform(article["adapter"])
        if qq and platform is not None and _is_group_id(article["group"]):
            try:
                await platform.call(
                    "send_group_msg",
                    {
                        "group_id": int(article["group"]),
                        "message": [
                            {"type": "at", "data": {"qq": qq}},
                            {"type": "text", "data": {"text": " " + text}},
                        ],
                    },
                )
                return
            except Exception as error:  # noqa: BLE001 - @ 不出去就退回纯文本
                self.logger.warning(self.t("logMentionFailed", error=type(error).__name__))
        await self.context.send_message(article["session"], f"@{name or qq} {text}" if qq else text)

    # ------------------------------------------------------------------ 指令

    @hook.command_group("审核", aliases={"review"})
    def review(self):
        """稿件审核认领与计数"""

    @review.command("统计", aliases={"stats"})
    async def stats(self, event: MessageEvent, month: str = ""):
        """笔者 / 审核者计数：/审核 统计 [YYYY-MM|本月|上月|全部]"""
        if not await self._guard(event):
            return
        try:
            scope = core.month_scope(month, core.now(self._zone))
        except ValueError:
            await event.send(self.t("badMonth"))
            return
        label = scope or self.t("scopeAll")
        board_scope = self._scope(event.adapter, event.group_id)
        rows = self._board.stats(board_scope, scope)
        if not rows:
            await event.send(self.t("statsEmpty", scope=label))
            return
        ordered = sorted(
            rows.items(),
            key=lambda item: (-(item[1]["claimed"] + item[1]["assigned"]), -item[1]["authored"], item[0]),
        )
        name_map = self._person_map(board_scope)
        lines = [self.t("statsHeader", scope=label, count=sum(row["authored"] for row in rows.values()))]
        for qq, row in ordered[:STATS_LIMIT]:
            lines.append(
                self.t(
                    "statsLine",
                    name=name_map.get(qq) or row["name"] or qq,
                    authored=row["authored"],
                    reviewed=row["claimed"] + row["assigned"],
                    claimed=row["claimed"],
                    assigned=row["assigned"],
                    done=row["done"],
                )
            )
        if len(ordered) > STATS_LIMIT:
            lines.append(self.t("statsMore", count=len(ordered) - STATS_LIMIT))
        await event.send("\n".join(lines))

    @review.command("待办", aliases={"todo"})
    async def todo(self, event: MessageEvent):
        """列出本群还没审完的稿件"""
        if not await self._guard(event):
            return
        now = core.now(self._zone)
        board_scope = self._scope(event.adapter, event.group_id)
        items = self._board.of(board_scope, core.ACTIVE)
        if not items:
            await event.send(self.t("todoEmpty"))
            return
        name_map = self._person_map(board_scope)
        lines = [self.t("todoHeader", count=len(items))]
        for article in items[:TODO_LIMIT]:
            author_name = name_map.get(str(article.get("author") or "")) or article["author_name"] or article["author"]
            if article["status"] == core.OPEN:
                lines.append(
                    self.t(
                        "todoOpen",
                        n=article["n"],
                        title=article["title"],
                        author=author_name,
                        left=self._left(article["deadline"], now),
                    )
                )
            else:
                reviewer_name = name_map.get(str(article.get("reviewer") or "")) or article["reviewer_name"] or article["reviewer"]
                lines.append(
                    self.t(
                        "todoBusy",
                        n=article["n"],
                        title=article["title"],
                        author=author_name,
                        reviewer=reviewer_name,
                        how=self.t("howClaimed" if article.get("via") == core.VIA_CLAIM else "howAssigned"),
                    )
                )
        if len(items) > TODO_LIMIT:
            lines.append(self.t("todoMore", count=len(items) - TODO_LIMIT))
        await event.send("\n".join(lines))

    def _left(self, deadline: str, now: datetime) -> str:
        minutes = math.ceil(core.remaining(deadline, now).total_seconds() / 60)
        if minutes <= 0:
            return self.t("overdue")
        if minutes < 60:
            return self.t("minutesLeft", n=minutes)
        if minutes % 60 == 0:
            return self.t("hoursOnlyLeft", h=minutes // 60)
        return self.t("hoursLeft", h=minutes // 60, m=minutes % 60)

    @review.command("完成", aliases={"done"})
    async def done(self, event: MessageEvent, n: int = 0):
        """标记审核完成：/审核 完成 [编号]"""
        if not await self._guard(event):
            return
        async with self._lock:
            article, reply = self._locate(
                event, n, by="reviewer", statuses=(core.CLAIMED, core.ASSIGNED), hint="needNumberDone"
            )
            article_id = article["id"] if article is not None else ""
            article_n = article["n"] if article is not None else n
            fast_allowed = (
                self._may_sync(event, article, self._is_bot_admin(event), author=True, reviewer=True)
                if article is not None
                else False
            )
        if not article_id:
            await event.send(reply)
            return
        is_admin = self._is_bot_admin(event) if fast_allowed else await self._is_admin(event)
        done_id = ""
        async with self._lock:
            article = self._board.get(article_id)
            if article is None or article["status"] not in (core.CLAIMED, core.ASSIGNED):
                reply = self.t("notFound", n=article_n)
            elif not self._may_sync(event, article, is_admin, author=True, reviewer=True):
                reply = self.t("notAllowedDone")
            else:
                snap = self._board.snapshot()
                n = article["n"]
                article.update(status=core.DONE, done_at=core.stamp(core.now(self._zone)))
                await self._commit(snap, state=True)
                done_id = article["id"]
                reply = self.t("done", n=n, title=article["title"], reviewer=article["reviewer_name"])
                self.logger.log(self.t("logDone", n=n, name=event.get_sender_name()))
        await event.send(reply)
        if done_id:
            self._cancel(done_id)

    @review.command("改派", aliases={"reassign"})
    async def reassign(self, event: MessageEvent, n: int = 0, target: str = ""):
        """换审核人：/审核 改派 <编号> <@新人 或 QQ号>"""
        if not await self._guard(event):
            return
        clean_target = target.strip()
        if clean_target:
            match = EXACT_TARGET_QQ.match(clean_target)
            qq = match[1] if match else ""
        else:
            self_id = str(getattr(self.context.get_platform(event.adapter), "self_id", "") or "")
            qq = core.mentioned_qq(event.segments, exclude=(self_id,) if self_id else ())
        if not QQ_NUMBER.match(qq):
            await event.send(self.t("reassignUsage"))
            return
        async with self._lock:
            article, reply = self._locate(
                event, n, by="reviewer", statuses=core.ACTIVE, hint="needNumberReassign"
            )
            if article is None:
                article_id, article_n, already, fast_allowed = "", n, False, False
            elif article["author"] == qq:
                article_id, article_n, already, fast_allowed = "", article["n"], False, False
                reply = self.t("reassignAuthor")
            else:
                article_id, article_n = article["id"], article["n"]
                already = article.get("reviewer") == qq
                fast_allowed = self._may_sync(
                    event, article, self._is_bot_admin(event), reviewer=True, target=qq
                )
        if not article_id:
            await event.send(reply)
            return
        is_admin = self._is_bot_admin(event) if fast_allowed else await self._is_admin(event)
        if not fast_allowed and not is_admin:
            await event.send(self.t("notAllowedReassign"))
            return
        name = "" if already else await self._display(event.adapter, event.group_id, qq)
        reassigned_id = ""
        async with self._lock:
            article = self._board.get(article_id)
            if article is None or article["status"] not in core.ACTIVE:
                reply = self.t("notFound", n=article_n)
            elif article["author"] == qq:
                reply = self.t("reassignAuthor")
            elif not self._may_sync(event, article, is_admin, reviewer=True, target=qq):
                reply = self.t("notAllowedReassign")
            elif article.get("reviewer") == qq:
                # 目标本来就是当前审核人：保留原状态、via 和计数，不做“认领化”。
                current_name = article.get("reviewer_name") or qq
                reply = self.t("reassigned", n=article["n"], title=article["title"], reviewer=current_name)
                reassigned_id = article["id"]
            else:
                scope = self._scope(event.adapter, event.group_id)
                name_map = self._person_map(scope)
                old_reviewer = str(article.get("reviewer") or "")
                old_name = name_map.get(old_reviewer) or article.get("reviewer_name") or old_reviewer
                snap = self._board.snapshot()
                resolved_name = name or self._name(event.adapter, event.group_id, qq, reviewers=name_map)
                mine = event.sender_id == qq  # 从别人手里自己接手算认领，管理员指定算指派
                self._review(
                    article,
                    qq,
                    resolved_name,
                    core.CLAIMED if mine else core.ASSIGNED,
                    core.VIA_CLAIM if mine else core.VIA_ASSIGN,
                    core.now(self._zone),
                )
                await self._commit(snap, state=True)
                reassigned_id = article["id"]
                if old_reviewer:
                    reply = self.t(
                        "reassignedFrom",
                        n=article["n"],
                        title=article["title"],
                        old_reviewer=old_name,
                        reviewer=resolved_name,
                    )
                else:
                    reply = self.t("reassigned", n=article["n"], title=article["title"], reviewer=resolved_name)
                self.logger.log(
                    self.t("logReassigned", n=article["n"], reviewer=resolved_name, by=event.get_sender_name())
                )
        await event.send(reply)
        if reassigned_id:
            self._cancel(reassigned_id)

    @review.command("撤回", aliases={"withdraw"})
    async def withdraw(self, event: MessageEvent, n: int = 0):
        """撤回误登记的稿件，不计入统计：/审核 撤回 [编号]"""
        if not await self._guard(event):
            return
        async with self._lock:
            scope = self._scope(event.adapter, event.group_id)
            if n:
                # 已完成的稿件只能按编号撤回，并且要群管理员来撤。
                article = next((a for a in self._board.of(scope) if a["n"] == n), None)
                reply = "" if article else self.t("notFound", n=n)
            else:
                # 不带编号：与完成 / 改派一致，只有唯一一篇未完成稿件时才自动选中。
                article, reply = self._locate(
                    event, 0, by="author", statuses=core.ACTIVE, hint="needNumberWithdraw"
                )
            article_id = article["id"] if article is not None else ""
            article_n = article["n"] if article is not None else n
            fast_allowed = (
                self._may_sync(
                    event, article, self._is_bot_admin(event), author=article["status"] != core.DONE
                )
                if article is not None
                else False
            )
        if not article_id:
            await event.send(reply or self.t("nothingToWithdraw"))
            return
        is_admin = self._is_bot_admin(event) if fast_allowed else await self._is_admin(event)
        withdrawn_id = ""
        async with self._lock:
            article = self._board.get(article_id)
            if article is None:
                reply = self.t("notFound", n=article_n)
            elif not self._may_sync(event, article, is_admin, author=article["status"] != core.DONE):
                reply = self.t("notAllowedWithdraw")
            else:
                snap = self._board.snapshot()
                self._board.remove(article_id)
                await self._commit(snap, state=True)
                withdrawn_id = article_id
                reply = self.t("withdrawn", n=article["n"], title=article["title"])
                self.logger.log(self.t("logWithdrawn", n=article["n"], by=event.get_sender_name()))
        await event.send(reply)
        if withdrawn_id:
            self._cancel(withdrawn_id)

    def _extract_targets(self, event: MessageEvent, args: tuple[str, ...]) -> tuple[list[str], str]:
        """从指令参数和 @ 消息段里提取 QQ 号列表（去重保序）以及剩余文本（称呼或标题）。"""
        self_id = str(getattr(self.context.get_platform(event.adapter), "self_id", "") or "")
        qqs: list[str] = []
        extra: list[str] = []
        for token in args:
            cleaned = token.strip()
            if not cleaned:
                continue
            match = EXACT_TARGET_QQ.match(cleaned)
            if match:
                qq = match[1]
                if qq != self_id and qq not in qqs:
                    qqs.append(qq)
            else:
                extra.append(cleaned)
        for qq in core.mentioned_qs(event.segments):
            if qq != self_id and qq not in qqs:
                qqs.append(qq)
        return qqs, " ".join(extra).strip()

    @review.command("作者", aliases={"authors", "author"})
    async def authors_cmd(self, event: MessageEvent, action: str = "", *args: str):
        """管理本群文章作者名单：/审核 作者 [添加|删除|清空|列表] [@成员 或 QQ号] [称呼]"""
        await self._roster_cmd(event, kind="author", action=action, args=args)

    @review.command("审核员", aliases={"reviewers", "reviewer"})
    async def reviewers_cmd(self, event: MessageEvent, action: str = "", *args: str):
        """管理本群审核员名单：/审核 审核员 [添加|删除|清空|列表] [@成员 或 QQ号] [称呼]"""
        await self._roster_cmd(event, kind="reviewer", action=action, args=args)

    async def _roster_cmd(
        self, event: MessageEvent, *, kind: str, action: str, args: tuple[str, ...]
    ) -> None:
        if not await self._guard(event):
            return
        scope = self._scope(event.adapter, event.group_id)
        act = action.strip().lower()
        is_author = kind == "author"
        if act in LIST_ACTIONS:
            entries = self._authors(scope) if is_author else self._reviewers(scope)
            if not entries:
                await event.send(self.t("authorsEmpty" if is_author else "reviewersEmpty"))
                return
            lines = [self.t("authorsHeader" if is_author else "reviewersHeader", count=len(entries))]
            for idx, (qq, name) in enumerate(entries, start=1):
                display = name or self._name(event.adapter, event.group_id, qq)
                lines.append(f"{idx}. {display} ({qq})")
            await event.send("\n".join(lines))
            return

        if act not in (ADD_ACTIONS | REMOVE_ACTIONS | CLEAR_ACTIONS):
            await event.send(self.t("authorsUsage" if is_author else "reviewersUsage"))
            return

        if not await self._is_admin(event):
            await event.send(self.t("notAllowedAdmin"))
            return

        if act in CLEAR_ACTIONS:
            async with self._lock:
                snap = self._board.snapshot()
                if is_author:
                    self._board.clear_authors(scope)
                else:
                    self._board.clear_reviewers(scope)
                await self._commit(snap, state=True)
            await event.send(self.t("authorsCleared" if is_author else "reviewersCleared"))
            return

        qqs, label = self._extract_targets(event, args)
        if not qqs:
            await event.send(self.t("authorsUsage" if is_author else "reviewersUsage"))
            return

        if act in ADD_ACTIONS:
            resolved_names: dict[str, str] = {}
            for qq in qqs:
                if label and len(qqs) == 1:
                    resolved_names[qq] = label[:20]
                else:
                    display = await self._display(event.adapter, event.group_id, qq)
                    resolved_names[qq] = "" if display == qq else display
            added_names: list[str] = []
            async with self._lock:
                snap = self._board.snapshot()
                base = self._config_people("authors" if is_author else "reviewers")
                changed = False
                for qq in qqs:
                    name = resolved_names.get(qq, "")
                    if is_author:
                        ok = self._board.add_author(scope, qq, name, base=base)
                    else:
                        ok = self._board.add_reviewer(scope, qq, name, base=base)
                    changed = changed or ok
                    added_names.append(name or qq)
                if changed:
                    await self._commit(snap, state=True)
            await event.send(
                self.t(
                    "authorsAdded" if is_author else "reviewersAdded",
                    members="、".join(added_names),
                )
            )
            return

        # REMOVE_ACTIONS
        removed: list[str] = []
        async with self._lock:
            snap = self._board.snapshot()
            base = self._config_people("authors" if is_author else "reviewers")
            name_map = self._person_map(scope)
            changed = False
            for qq in qqs:
                ok = (
                    self._board.remove_author(scope, qq, base=base)
                    if is_author
                    else self._board.remove_reviewer(scope, qq, base=base)
                )
                if ok:
                    changed = True
                    removed.append(name_map.get(qq) or qq)
            if changed:
                await self._commit(snap, state=True)
        if not removed:
            await event.send(self.t("rosterNotFound"))
            return
        await event.send(
            self.t(
                "authorsRemoved" if is_author else "reviewersRemoved",
                members="、".join(removed),
            )
        )

    @review.command("登记", aliases={"register", "add"})
    async def register_cmd(self, event: MessageEvent, *args: str):
        """管理员指定作者（及可选审核员）登记稿件：/审核 登记 <@作者 或 QQ号> [标题] [@审核员 或 QQ号]"""
        if not await self._guard(event):
            return
        if not await self._is_admin(event):
            await event.send(self.t("notAllowedAdmin"))
            return
        qqs, title_text = self._extract_targets(event, args)
        if not qqs:
            await event.send(self.t("registerUsage"))
            return
        author_qq = qqs[0]
        reviewer_qq = qqs[1] if len(qqs) >= 2 else ""
        if reviewer_qq and reviewer_qq == author_qq:
            await event.send(self.t("reassignAuthor"))
            return
        author_name = await self._display(event.adapter, event.group_id, author_qq)
        reviewer_name = (
            await self._display(event.adapter, event.group_id, reviewer_qq) if reviewer_qq else ""
        )
        scope = self._scope(event.adapter, event.group_id)
        now = core.now(self._zone)
        minutes = self._minutes("claim_minutes")
        quote = core.quoted_message(event.segments)
        async with self._lock:
            snap = self._board.snapshot()
            file_entry = self._recent_by_message(scope, quote) or self._recent_file(
                event, now, scope, author=author_qq
            )
            n = self._board.next_number(scope)
            article = self._build_article(
                event,
                scope,
                n,
                "",
                file_entry,
                now,
                minutes,
                author=author_qq,
                author_name=author_name,
                title_override=title_text,
            )
            if reviewer_qq:
                self._review(
                    article, reviewer_qq, reviewer_name, core.ASSIGNED, core.VIA_ASSIGN, now
                )
            self._board.add(article)
            await self._commit(snap, state=True)
            snapshot = dict(article)
        self.logger.log(
            self.t(
                "logRegistered",
                n=snapshot["n"],
                title=snapshot["title"],
                author=author_name,
                reviewer=reviewer_name or "-",
                by=event.get_sender_name(),
            )
        )
        if reviewer_qq:
            await self._say(
                snapshot,
                self.t(
                    "registerAssigned",
                    n=snapshot["n"],
                    title=snapshot["title"],
                    author=author_name,
                    reviewer=reviewer_name,
                ),
                reviewer_qq,
                reviewer_name,
            )
        else:
            self._schedule(snapshot["id"])
            template = (
                "submitAnnounce"
                if [qq for qq, _ in self._reviewers(scope) if qq != author_qq]
                else "submitAnnounceFree"
            )
            await event.send(
                self.t(
                    template,
                    n=snapshot["n"],
                    title=snapshot["title"],
                    author=author_name,
                    claim=self._claim_word(),
                    minutes=minutes,
                )
            )

    @review.command("改作者", aliases={"setauthor", "reauthor"})
    async def set_author_cmd(self, event: MessageEvent, n: int = 0, target: str = ""):
        """管理员修改稿件作者：/审核 改作者 <编号> <@新作者 或 QQ号>"""
        if not await self._guard(event):
            return
        if not await self._is_admin(event):
            await event.send(self.t("notAllowedAdmin"))
            return
        clean_target = target.strip()
        if clean_target:
            match = EXACT_TARGET_QQ.match(clean_target)
            qq = match[1] if match else ""
        else:
            self_id = str(getattr(self.context.get_platform(event.adapter), "self_id", "") or "")
            qq = core.mentioned_qq(event.segments, exclude=(self_id,) if self_id else ())
        if not n or not QQ_NUMBER.match(qq):
            await event.send(self.t("setAuthorUsage"))
            return
        scope = self._scope(event.adapter, event.group_id)
        new_name = await self._display(event.adapter, event.group_id, qq)
        async with self._lock:
            article = next((a for a in self._board.of(scope) if a["n"] == n), None)
            if article is None:
                reply = self.t("notFound", n=n)
            elif article.get("reviewer") and article.get("reviewer") == qq:
                reply = self.t("setAuthorIsReviewer")
            else:
                snap = self._board.snapshot()
                name_map = self._person_map(scope)
                old_qq = str(article.get("author") or "")
                old_name = name_map.get(old_qq) or article.get("author_name") or old_qq
                article["author"] = qq
                article["author_name"] = new_name or self._name(
                    event.adapter, event.group_id, qq, reviewers=name_map
                )
                await self._commit(snap, state=True)
                reply = self.t(
                    "authorChanged",
                    n=article["n"],
                    title=article["title"],
                    old_author=old_name,
                    author=article["author_name"],
                )
                self.logger.log(
                    self.t(
                        "logAuthorChanged",
                        n=article["n"],
                        author=article["author_name"],
                        by=event.get_sender_name(),
                    )
                )
        await event.send(reply)

    async def _guard(self, event: MessageEvent) -> bool:
        """指令只在启用的 QQ 群里可用；不满足时回一句说明。"""
        if event.platform != "qq" or not event.is_group:
            await event.send(self.t("groupOnly"))
            return False
        if not self._enabled(event.group_id):
            await event.send(self.t("groupDisabled"))
            return False
        return True

    def _locate(
        self, event: MessageEvent, n: int, *, by: str, statuses: tuple[str, ...], hint: str
    ) -> tuple[dict | None, str]:
        """按编号找稿件；编号为 0 时找发送者名下（``by`` 字段）唯一的一篇。返回 (稿件, 错误提示)。"""
        candidates = self._board.of(self._scope(event.adapter, event.group_id), statuses)
        if n:
            article = next((a for a in candidates if a["n"] == n), None)
            return (article, "") if article else (None, self.t("notFound", n=n))
        mine = [a for a in candidates if a.get(by) == event.sender_id]
        if len(mine) == 1:
            return mine[0], ""
        return None, self.t(hint) if mine else self.t("nothingMine")
