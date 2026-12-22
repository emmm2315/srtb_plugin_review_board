"""ShiritaiBot 插件：稿件审核的认领、超时指派与计数。

唤醒式设计：只有以触发词（默认「@审核」）开头的消息才登记稿件。修改稿、闲聊和普通的
@全体成员一概不碰；也不解析任何文件内容，文件名只用来当标题。
"""

from __future__ import annotations

import asyncio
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
STATS_LIMIT = 30
TODO_LIMIT = 30
# 重启前已经超时的稿件等协议端连上再指派。
STARTUP_GRACE = 8
DISCONNECTED_RETRY_SECONDS = 30
MAX_DISCONNECTED_RETRIES = 3


def _is_group_id(group: str) -> bool:
    return bool(group) and group.isascii() and group.isdecimal()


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
        for group in self._words("groups"):
            if not _is_group_id(group):
                self.logger.warning(self.t("logInvalidGroup", group=group))
        if not self._words("trigger_words"):
            self.logger.warning(self.t("logNoTrigger"))
        raw_claim_words = self._words("claim_words")
        if raw_claim_words and not any(core.claim_key(word) for word in raw_claim_words):
            self.logger.warning(self.t("logInvalidClaimWords"))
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
        enabled_open = [article for article in self._board.open_all() if self._enabled(article["group"])]
        self.logger.log(self.t("logStarted", open=len(enabled_open)))
        # 重载或重启前挂起的认领时限接着计时（跳过已禁用的群）。
        for article in enabled_open:
            self._schedule(article["id"], STARTUP_GRACE)

    async def terminate(self) -> None:
        tasks, self._tasks = list(self._tasks.values()), {}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _persist(self, *, state: bool = False, handled: bool = False) -> None:
        if state:
            await self.put_kv_data("state", self._board.dump_state())
        if handled:
            try:
                await self.put_kv_data("handled", self._board.dump_handled())
            except Exception as error:  # noqa: BLE001 - state 已落盘时不让上层误回滚
                if not state:
                    raise
                self.logger.warning(self.t("logHandledSaveFailed", error=type(error).__name__))

    # ------------------------------------------------------------------ 配置

    def _words(self, key: str) -> list[str]:
        return [str(word).strip() for word in self.config.get(key) or [] if str(word).strip()]

    def _claim_words(self) -> list[str]:
        # 提示文案和实际匹配必须使用同一份词表：留空或全是标点时都回退到「认领」。
        return [word for word in self._words("claim_words") if core.claim_key(word)] or ["认领"]

    def _claim_word(self) -> str:
        return self._claim_words()[0]

    def _reviewers(self) -> list[tuple[str, str]]:
        """强制审核顺序 [(QQ, 称呼)]；无效或重复的 QQ 已在启动时记过日志并去重。"""
        result = []
        seen: set[str] = set()
        for entry in self.config.get("reviewers") or []:
            if isinstance(entry, dict):
                qq = str(entry.get("qq") or "").strip()
                if QQ_NUMBER.match(qq) and qq not in seen:
                    seen.add(qq)
                    result.append((qq, str(entry.get("name") or "").strip()))
        return result

    def _reviewer_map(self) -> dict[str, str]:
        return dict(self._reviewers())

    def _minutes(self, key: str) -> int:
        return max(1, int(self.config.get(key) or 0))

    def _enabled(self, group: str) -> bool:
        groups = {str(item).strip() for item in self.config.get("groups") or [] if str(item).strip()}
        return not groups or group in groups

    @staticmethod
    def _scope(adapter: str, group: str) -> str:
        return core.scope_key(adapter, group)

    def _name(self, adapter: str, group: str, qq: str, fallback: str = "", reviewers: dict[str, str] | None = None) -> str:
        """显示名：配置里的称呼 > 群里见过的名片 > 调用方给的名字 > QQ 号。"""
        configured = (self._reviewer_map() if reviewers is None else reviewers).get(qq, "")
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

    async def _is_admin(self, event: MessageEvent) -> bool:
        """机器人主人、群主或管理员返回 True（必须在锁外调用）。"""
        if event.is_owner:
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
        if event.platform != "qq":  # 官方 QQ 机器人渠道拿不到消息段，也不支持 @
            return
        if not self._enabled(event.group_id):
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
            await self._record_file(event, file, now, attach_late=True)
        if core.match_claim(event.text, self._claim_words()) and await self._claim(event, now):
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

    async def _submit(self, event: MessageEvent, trigger: str, file_name: str, now: datetime) -> None:
        scope = self._scope(event.adapter, event.group_id)
        event_key = core.action_key("submit", event.adapter, event.group_id, event.message_id)
        file_key = core.action_key("file", event.adapter, event.group_id, event.message_id) if file_name else ""
        word = core.revision_word(event.text, self._words("revision_words"), trigger=trigger)
        minutes = self._minutes("claim_minutes")
        article = None
        new_recent = None
        async with self._lock:
            if event_key and self._board.is_handled(event_key):
                return
            if self._board.find_by_message(event.message_id, scope=scope):
                added, evicted = self._board.record_handled(event_key)
                if added:
                    try:
                        await self._persist(handled=True)
                    except Exception:
                        self._board.revert_handled(event_key, evicted)
                        raise
                return
            submit_added, submit_evicted = self._board.record_handled(event_key)
            if word:
                # 修改稿被跳过的结论持久记录，但绝不把附带文件放进 _recent，以免污染后续新稿。
                if submit_added:
                    try:
                        await self._persist(handled=True)
                    except Exception:
                        self._board.revert_handled(event_key, submit_evicted)
                        raise
            else:
                file_added, file_evicted = (False, None)
                if file_name:
                    new_recent = {
                        "scope": scope,
                        "group": event.group_id,
                        "user": event.sender_id,
                        "message_id": event.message_id,
                        "name": file_name,
                        "time": now,
                    }
                    file = new_recent
                    file_added, file_evicted = self._board.record_handled(file_key)
                else:
                    file = self._recent_file(event, now, scope)
                typed = core.title_from_text(event.text, trigger)
                extracted = core.file_title(file["name"]) if file else ""
                if typed:
                    title, title_from = typed, "text"
                elif extracted:
                    title, title_from = extracted, "file"
                else:
                    title, title_from = self.t("unnamed"), "none"
                prev_seq = self._board.seq.get(scope)
                n = self._board.next_number(scope)
                article = {
                    "id": core.Board.key(scope, n),
                    "scope": scope,
                    "n": n,
                    "group": event.group_id,
                    "adapter": event.adapter,
                    "session": event.session,
                    "author": event.sender_id,
                    "author_name": self._name(
                        event.adapter, event.group_id, event.sender_id, event.sender_name
                    ),
                    "title": title,
                    "title_from": title_from,
                    "source": "file" if file else "text",
                    "file_name": file["name"] if file else "",
                    "file_message_id": file["message_id"] if file else "",
                    "message_id": event.message_id,
                    "announce_message_id": "",
                    "time": core.stamp(now),
                    "deadline": core.stamp(now + timedelta(minutes=minutes)),
                    "status": core.OPEN,
                    "via": "",
                    "reviewer": "",
                    "reviewer_name": "",
                    "reviewed_at": "",
                    "done_at": "",
                }
                self._board.add(article)
                try:
                    await self._persist(state=True, handled=submit_added or file_added)
                except Exception:
                    self._board.remove(article["id"])
                    if prev_seq is None:
                        self._board.seq.pop(scope, None)
                    else:
                        self._board.seq[scope] = prev_seq
                    if file_added:
                        self._board.revert_handled(file_key, file_evicted)
                    if submit_added:
                        self._board.revert_handled(event_key, submit_evicted)
                    raise
                if new_recent is not None:
                    self._recent.append(new_recent)
        if word:
            self.logger.log(self.t("logRevision", name=event.get_sender_name(), word=word))
            await event.send(self.t("revisionSkipped", word=word))
            return
        assert article is not None
        self._schedule(article["id"])
        self.logger.log(self.t("logSubmitted", n=n, title=title, name=article["author_name"]))
        # 没有可指派的审核人时，公告里不提指派。
        template = (
            "submitAnnounce"
            if [qq for qq, _ in self._reviewers() if qq != event.sender_id]
            else "submitAnnounceFree"
        )
        text = self.t(
            template,
            n=n,
            title=title,
            author=article["author_name"],
            claim=self._claim_word(),
            minutes=minutes,
        )
        await self._announce(event, article, text)

    async def _announce(self, event: MessageEvent, article: dict, text: str) -> None:
        """发出新稿公告，尽量保存协议端返回的 message_id 以便群友引用公告直接认领。"""
        announce_mid = ""
        platform = self.context.get_platform(article["adapter"])
        if platform is not None and _is_group_id(article["group"]):
            try:
                receipt = await platform.call(
                    "send_group_msg",
                    {
                        "group_id": int(article["group"]),
                        "message": [{"type": "text", "data": {"text": text}}],
                    },
                )
                if isinstance(receipt, dict) and receipt.get("message_id") is not None:
                    announce_mid = str(receipt["message_id"])
            except Exception as error:  # noqa: BLE001 - 直发失败时退回宿主发送队列
                self.logger.warning(self.t("logAnnounceFailed", error=type(error).__name__))
                await event.send(text)
        else:
            await event.send(text)
        if announce_mid:
            async with self._lock:
                live = self._board.get(article["id"])
                if live is not None:
                    previous = live.get("announce_message_id", "")
                    live["announce_message_id"] = announce_mid
                    try:
                        await self._persist(state=True)
                    except Exception:
                        live["announce_message_id"] = previous
                        self.logger.warning(self.t("logAnnounceFailed", error="SaveError"))

    def _recent_file(self, event: MessageEvent, now: datetime, scope: str) -> dict | None:
        """往前 ``attach_minutes`` 内笔者发的最后一个群文件；已经用在别的稿件上的不重复用。"""
        used = self._board.used_files(scope)
        window = timedelta(minutes=self._minutes("attach_minutes"))
        for entry in reversed(self._recent):
            if entry["scope"] != scope or entry["user"] != event.sender_id:
                continue
            if now - entry["time"] > window:
                break  # _recent 按时间顺序排列，再往前的都超出窗口
            if entry["message_id"] not in used:
                return entry
        return None

    async def _record_file(
        self, event: MessageEvent, file: str, now: datetime, *, attach_late: bool
    ) -> None:
        """记录文件消息；同一文件消息被重放时直接忽略。"""
        scope = self._scope(event.adapter, event.group_id)
        event_key = core.action_key("file", event.adapter, event.group_id, event.message_id)
        async with self._lock:
            if event_key and self._board.is_handled(event_key):
                return
            handled_added, evicted = self._board.record_handled(event_key)
            entry = {
                "scope": scope,
                "group": event.group_id,
                "user": event.sender_id,
                "message_id": event.message_id,
                "name": file,
                "time": now,
            }
            target, before = (self._attach_late(scope, event, file, now) if attach_late else (None, None))
            state_changed = target is not None
            if state_changed or handled_added:
                try:
                    await self._persist(state=state_changed, handled=handled_added)
                except Exception:
                    if target is not None and before is not None:
                        target.clear()
                        target.update(before)
                    if handled_added:
                        self._board.revert_handled(event_key, evicted)
                    raise
            self._recent.append(entry)

    def _attach_late(
        self, scope: str, event: MessageEvent, file: str, now: datetime
    ) -> tuple[dict | None, dict | None]:
        cutoff = now - timedelta(seconds=LATE_ATTACH_SECONDS)
        # 兼容升级前没有 file_message_id 占用标记的旧状态：同一 message_id 不能补两篇。
        if event.message_id and event.message_id in self._board.used_files(scope):
            return None, None
        for article in reversed(self._board.of(scope, core.ACTIVE)):
            if core.parse(article["time"]) < cutoff:
                break
            if article["author"] != event.sender_id or article["file_name"]:
                continue
            before = dict(article)
            article["file_name"] = file
            article["file_message_id"] = event.message_id
            article["source"] = "file"
            if article.get("title_from") == "none":  # 触发时没写标题，现在用文件名补上
                file_title = core.file_title(file)
                if file_title:
                    article["title"] = file_title
                    article["title_from"] = "file"
            return article, before
        return None, None

    async def _claim(self, event: MessageEvent, now: datetime) -> bool:
        """处理认领。群里没有待认领的稿件时返回 False，消息照常往下走且不写库。"""
        quote = core.quoted_message(event.segments)
        scope = self._scope(event.adapter, event.group_id)
        event_key = core.action_key("claim", event.adapter, event.group_id, event.message_id)
        claimed_id = ""
        reply = ""
        async with self._lock:
            # 认领消息记到持久 handled 桶里，重载后重放不能再消耗另一篇待认领稿件。
            if event_key and self._board.is_handled(event_key):
                return True
            opens = self._board.open(scope)
            if not opens:
                return False
            handled_added, evicted = self._board.record_handled(event_key)
            article = None
            if quote:
                # 给了引用就只认那一篇（触发消息 / 机器人公告 / 群文件）；未命中不能改认领其它稿。
                article = next(
                    (
                        a
                        for a in opens
                        if quote in (a.get("message_id"), a.get("announce_message_id"), a.get("file_message_id"))
                    ),
                    None,
                )
                if article is None:
                    existing = self._board.find_by_quote(quote, scope=scope)
                    if existing is not None and existing.get("status") == core.DONE:
                        reply = self.t("quotedDone", n=existing["n"], title=existing["title"])
                    elif existing is not None and existing.get("status") in (core.CLAIMED, core.ASSIGNED):
                        reviewer = (
                            self._reviewer_map().get(str(existing.get("reviewer") or ""))
                            or existing.get("reviewer_name")
                            or existing.get("reviewer")
                        )
                        how = self.t(
                            "howClaimed" if existing.get("via") == core.VIA_CLAIM else "howAssigned"
                        )
                        reply = self.t(
                            "quotedTaken",
                            n=existing["n"],
                            title=existing["title"],
                            reviewer=reviewer,
                            how=how,
                        )
                    else:
                        reply = self.t("quotedNotOpen")
            else:
                article = opens[-1]
            if article is not None:
                if article["author"] == event.sender_id:
                    reply = self.t("selfClaim")
                    if handled_added:
                        try:
                            await self._persist(handled=True)
                        except Exception:
                            self._board.revert_handled(event_key, evicted)
                            raise
                else:
                    before = dict(article)
                    name = self._name(
                        event.adapter, event.group_id, event.sender_id, event.sender_name
                    )
                    self._review(article, event.sender_id, name, core.CLAIMED, core.VIA_CLAIM, now)
                    try:
                        await self._persist(state=True, handled=handled_added)
                    except Exception:
                        article.clear()
                        article.update(before)
                        if handled_added:
                            self._board.revert_handled(event_key, evicted)
                        raise
                    claimed_id = article["id"]
                    reply = self.t("claimed", n=article["n"], title=article["title"], reviewer=name)
                    self.logger.log(self.t("logClaimed", n=article["n"], reviewer=name))
            elif handled_added:
                try:
                    await self._persist(handled=True)
                except Exception:
                    self._board.revert_handled(event_key, evicted)
                    raise
        if claimed_id:
            self._cancel(claimed_id)
        await event.send(reply)
        return True

    @staticmethod
    def _review(article: dict, qq: str, name: str, status: str, via: str, now: datetime) -> None:
        article.update(
            reviewer=qq, reviewer_name=name, status=status, via=via, reviewed_at=core.stamp(now)
        )

    # ------------------------------------------------------------------ 超时指派

    def _schedule(self, article_id: str, grace: float = 0.0, attempt: int = 0) -> None:
        self._cancel(article_id)
        task = asyncio.create_task(
            self._deadline(article_id, grace, attempt), name=f"review-board:{article_id}"
        )
        self._tasks[article_id] = task

    def _cancel(self, article_id: str) -> None:
        task = self._tasks.pop(article_id, None)
        if task is not None:
            task.cancel()

    async def _deadline(self, article_id: str, grace: float, attempt: int = 0) -> None:
        try:
            article = self._board.get(article_id)
            left = core.remaining(article["deadline"], core.now(self._zone)).total_seconds() if article else 0
            await asyncio.sleep(max(grace, left))
            await self._assign(article_id, attempt=attempt)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - 指派失败不能让任务悄悄死掉
            self.logger.error(self.t("logAssignFailed", error=type(error).__name__), exc=error)
        finally:
            if self._tasks.get(article_id) is asyncio.current_task():
                self._tasks.pop(article_id, None)

    async def _assign(self, article_id: str, attempt: int = 0) -> None:
        async with self._lock:
            article = self._board.get(article_id)
            if article is None or article["status"] != core.OPEN or not self._enabled(article["group"]):
                return
            adapter = article["adapter"]
            group = article["group"]
            author = article["author"]
            scope = article.get("scope") or self._scope(adapter, group)
            snapshot = dict(article)
        platform = self.context.get_platform(adapter)
        if (
            platform is not None
            and getattr(platform, "status", "connected") != "connected"
            and attempt < MAX_DISCONNECTED_RETRIES
        ):
            self.logger.debug(
                self.t("logAssignDeferred", n=snapshot["n"], attempt=attempt + 1)
            )
            self._schedule(article_id, DISCONNECTED_RETRY_SECONDS, attempt + 1)
            return

        qq = ""
        name = ""
        text = ""
        minutes = self._minutes("claim_minutes")
        max_rounds = max(3, len(self._reviewers()) + 1)
        for round_index in range(max_rounds):
            async with self._lock:
                article = self._board.get(article_id)
                if article is None or article["status"] != core.OPEN or not self._enabled(article["group"]):
                    return
                order = self._reviewers()
                candidate_qq, _ = self._board.peek_forced(scope, [item[0] for item in order], author)
                if not candidate_qq:
                    text = self.t(
                        "nobodyToAssign",
                        n=article["n"],
                        title=article["title"],
                        minutes=minutes,
                        claim=self._claim_word(),
                    )
                    self.logger.warning(self.t("logNobody", n=article["n"]))
                    snapshot = dict(article)
                    break
            candidate_name = await self._display(adapter, group, candidate_qq)
            async with self._lock:
                article = self._board.get(article_id)
                if article is None or article["status"] != core.OPEN or not self._enabled(article["group"]):
                    return
                order = self._reviewers()
                actual_qq, next_cursor = self._board.peek_forced(scope, [item[0] for item in order], author)
                if not actual_qq:
                    text = self.t(
                        "nobodyToAssign",
                        n=article["n"],
                        title=article["title"],
                        minutes=minutes,
                        claim=self._claim_word(),
                    )
                    self.logger.warning(self.t("logNobody", n=article["n"]))
                    snapshot = dict(article)
                    break
                if actual_qq != candidate_qq and round_index < max_rounds - 1:
                    continue
                qq = actual_qq
                name = candidate_name if actual_qq == candidate_qq else self._name(adapter, group, actual_qq)
                before = dict(article)
                prev_cursor = self._board.cursor.get(scope)
                self._board.cursor[scope] = next_cursor
                self._review(article, qq, name, core.ASSIGNED, core.VIA_ASSIGN, core.now(self._zone))
                try:
                    await self._persist(state=True)
                except Exception:
                    article.clear()
                    article.update(before)
                    if prev_cursor is None:
                        self._board.cursor.pop(scope, None)
                    else:
                        self._board.cursor[scope] = prev_cursor
                    raise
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
        rows = self._board.stats(self._scope(event.adapter, event.group_id), scope)
        if not rows:
            await event.send(self.t("statsEmpty", scope=label))
            return
        ordered = sorted(
            rows.items(),
            key=lambda item: (-(item[1]["claimed"] + item[1]["assigned"]), -item[1]["authored"], item[0]),
        )
        reviewer_map = self._reviewer_map()
        lines = [self.t("statsHeader", scope=label, count=sum(row["authored"] for row in rows.values()))]
        for qq, row in ordered[:STATS_LIMIT]:
            lines.append(
                self.t(
                    "statsLine",
                    name=reviewer_map.get(qq) or row["name"] or qq,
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
        items = self._board.of(self._scope(event.adapter, event.group_id), core.ACTIVE)
        if not items:
            await event.send(self.t("todoEmpty"))
            return
        reviewer_map = self._reviewer_map()
        lines = [self.t("todoHeader", count=len(items))]
        for article in items[:TODO_LIMIT]:
            author_name = reviewer_map.get(str(article.get("author") or "")) or article["author_name"] or article["author"]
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
                reviewer_name = reviewer_map.get(str(article.get("reviewer") or "")) or article["reviewer_name"] or article["reviewer"]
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
            if article is None:
                await event.send(reply)
                return
            article_id = article["id"]
            article_n = article["n"]
            fast_allowed = self._may_sync(event, article, event.is_owner, author=True, reviewer=True)
        is_admin = event.is_owner if fast_allowed else await self._is_admin(event)
        done_id = ""
        async with self._lock:
            article = self._board.get(article_id)
            if article is None or article["status"] not in (core.CLAIMED, core.ASSIGNED):
                reply = self.t("notFound", n=article_n)
            elif not self._may_sync(event, article, is_admin, author=True, reviewer=True):
                reply = self.t("notAllowedDone")
            else:
                before = dict(article)
                n = article["n"]
                article.update(status=core.DONE, done_at=core.stamp(core.now(self._zone)))
                try:
                    await self._persist(state=True)
                except Exception:
                    article.clear()
                    article.update(before)
                    raise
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
                await event.send(reply)
                return
            if article["author"] == qq:
                await event.send(self.t("reassignAuthor"))
                return
            article_id = article["id"]
            article_n = article["n"]
            already = article.get("reviewer") == qq
            fast_allowed = self._may_sync(event, article, event.is_owner, reviewer=True, target=qq)
        is_admin = event.is_owner if fast_allowed else await self._is_admin(event)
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
                reviewer_map = self._reviewer_map()
                old_reviewer = str(article.get("reviewer") or "")
                old_name = reviewer_map.get(old_reviewer) or article.get("reviewer_name") or old_reviewer
                before = dict(article)
                now = core.now(self._zone)
                resolved_name = name or self._name(event.adapter, event.group_id, qq, reviewers=reviewer_map)
                mine = event.sender_id == qq  # 从别人手里自己接手算认领，管理员指定算指派
                self._review(
                    article,
                    qq,
                    resolved_name,
                    core.CLAIMED if mine else core.ASSIGNED,
                    core.VIA_CLAIM if mine else core.VIA_ASSIGN,
                    now,
                )
                try:
                    await self._persist(state=True)
                except Exception:
                    article.clear()
                    article.update(before)
                    raise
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
            if article is None:
                await event.send(reply or self.t("nothingToWithdraw"))
                return
            article_id = article["id"]
            article_n = article["n"]
            fast_allowed = self._may_sync(
                event, article, event.is_owner, author=article["status"] != core.DONE
            )
        is_admin = event.is_owner if fast_allowed else await self._is_admin(event)
        withdrawn_id = ""
        async with self._lock:
            article = self._board.get(article_id)
            if article is None:
                reply = self.t("notFound", n=article_n)
            elif not self._may_sync(event, article, is_admin, author=article["status"] != core.DONE):
                reply = self.t("notAllowedWithdraw")
            else:
                self._board.remove(article_id)
                try:
                    await self._persist(state=True)
                except Exception:
                    self._board.add(article)
                    raise
                withdrawn_id = article_id
                reply = self.t("withdrawn", n=article["n"], title=article["title"])
                self.logger.log(self.t("logWithdrawn", n=article["n"], by=event.get_sender_name()))
        await event.send(reply)
        if withdrawn_id:
            self._cancel(withdrawn_id)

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
