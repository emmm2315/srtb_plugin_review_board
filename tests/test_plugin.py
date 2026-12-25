"""用框架真实的装饰器 / 分发 / 指令绑定加载 main.py，宿主服务用假的。"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import unittest
from datetime import timedelta
from pathlib import Path

import harness
from srtb_plugin_review_board import core

PLUGIN = Path(__file__).resolve().parent.parent / "srtb_plugin_review_board"
AUTHOR, B, C, D = "10001", "10002", "10003", "10004"
REVIEWERS = [
    {"__template_key": "reviewer", "qq": B, "name": "乙"},
    {"__template_key": "reviewer", "qq": C, "name": "丙"},
    {"__template_key": "reviewer", "qq": AUTHOR, "name": "甲"},
]


class PluginCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        harness.bootstrap()
        from shiritaibot.i18n import DEFAULT_LOCALE, set_instance_locale

        set_instance_locale(DEFAULT_LOCALE)
        self.host = harness.FakeHost()
        self.plugin = harness.make_plugin(self.host)
        self.bus = harness.make_bus(self.plugin)
        self.bus.send = self.host.enqueue
        await self.plugin.initialize()
        self.ids = itertools.count(1)

    async def asyncTearDown(self):
        await self.plugin.terminate()

    # 工具 -----------------------------------------------------------------------

    async def restart(self, **settings):
        await self.plugin.terminate()
        self.plugin = harness.make_plugin(self.host, **settings)
        self.bus = harness.make_bus(self.plugin)
        self.bus.send = self.host.enqueue
        await self.plugin.initialize()

    def replies(self):
        taken, self.host.replies = self.host.replies, []
        return taken

    def sent_groups(self):
        """协议端收到的 send_group_msg 参数。"""
        return [params for action, params in self.host.platform_.calls if action == "send_group_msg"]

    def sent_texts(self):
        return [
            "".join(part["data"]["text"] for part in params["message"] if part["type"] == "text")
            for params in self.sent_groups()
        ]

    def clear_sent(self):
        self.host.replies.clear()
        self.host.platform_.calls = [
            call for call in self.host.platform_.calls if call[0] != "send_group_msg"
        ]

    def articles(self, group=harness.GROUP, adapter=None):
        adapter = harness.ADAPTER if adapter is None else adapter
        return self.plugin._board.of(core.scope_key(adapter, group))

    async def hear(
        self, text, user, *, name="", segments=(), wake=False, owner=False, mid=None, adapter=None
    ):
        """一条群消息走 dispatch()，和适配器处理未唤醒消息的路径一致。"""
        adapter = harness.ADAPTER if adapter is None else adapter
        event = harness.message(
            text,
            user,
            mid=mid or f"m{next(self.ids)}",
            name=name,
            segments=segments,
            wake=wake,
            owner=owner,
            adapter=adapter,
        )
        await self.bus.dispatch(event)
        return event

    async def command(
        self, text, user, *, name="", segments=(), owner=False, group=harness.GROUP, adapter=None
    ):
        adapter = harness.ADAPTER if adapter is None else adapter
        event = harness.message(
            text,
            user,
            mid=f"c{next(self.ids)}",
            name=name,
            segments=segments,
            wake=True,
            owner=owner,
            group=group,
            adapter=adapter,
        )
        handled = await self.bus.dispatch_command(event)
        await asyncio.gather(*list(self.bus.tasks))
        return handled, self.replies()

    async def submit(self, user=AUTHOR, name="甲", text="@审核", mid=None):
        return await self.hear(text, user, name=name, mid=mid)

    async def expire(self, article):
        """把认领时限拨到过去，等指派任务跑完。"""
        article["deadline"] = core.stamp(core.now(self.plugin._zone) - timedelta(seconds=1))
        self.plugin._schedule(article["id"])
        loop = asyncio.get_running_loop()
        limit = loop.time() + 3
        while article["id"] in self.plugin._tasks and loop.time() < limit:
            await asyncio.sleep(0.01)
        self.assertNotIn(article["id"], self.plugin._tasks, "后台任务没有按时跑完")

    # 登记 -----------------------------------------------------------------------

    async def test_file_then_trigger_then_claim(self):
        await self.restart(auto_file_dispatch=False)
        await self.hear("", AUTHOR, name="甲", mid="f1", segments=[harness.file_segment("科普第1期.docx")])
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.sent_groups(), [])

        event = await self.submit()
        self.assertTrue(event.is_stopped, "触发消息不应再交给模型")
        (announce,) = self.replies()
        self.assertEqual(self.sent_groups(), [])
        self.assertIn("新稿件 #1：《科普第1期》", announce)
        self.assertIn("笔者：甲", announce)
        self.assertIn("回复「认领」认领审核", announce)
        self.assertNotIn("指派", announce)  # 还没配置强制审核顺序

        (article,) = self.articles()
        self.assertEqual((article["status"], article["author"], article["author_name"]), (core.OPEN, AUTHOR, "甲"))
        self.assertEqual((article["source"], article["file_name"], article["title"]), ("file", "科普第1期.docx", "科普第1期"))
        self.assertEqual(article["deadline"][:16], (core.now(self.plugin._zone) + timedelta(minutes=30)).isoformat()[:16])
        self.assertIn(article["id"], self.plugin._tasks)
        self.assertEqual(self.host.kv["srtb_plugin_review_board:state"]["articles"][article["id"]]["title"], "科普第1期")

        event = await self.hear("认领！", B, name="乙")
        self.assertTrue(event.is_stopped)
        self.assertIn("✅ #1《科普第1期》已由 乙 认领审核", self.replies()[0])
        self.assertEqual((article["status"], article["reviewer"], article["reviewer_name"], article["via"]), (core.CLAIMED, B, "乙", core.VIA_CLAIM))
        self.assertNotIn(article["id"], self.plugin._tasks)

        # 已经有审核人之后，「认领」只是普通聊天，不写 KV。
        kv_before = dict(self.host.kv)
        event = await self.hear("认领", C, name="丙")
        self.assertFalse(event.is_stopped)
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.host.kv, kv_before)

    async def test_author_cannot_claim_own_article_and_timer_stays_alive(self):
        await self.restart(reviewers=REVIEWERS)
        await self.submit()
        article = self.articles()[0]
        self.clear_sent()
        event = await self.hear("认领", AUTHOR, name="甲")
        self.assertTrue(event.is_stopped)
        self.assertIn("笔者不能审核自己的稿件", self.replies()[0])
        self.assertEqual(article["status"], core.OPEN)
        self.assertIn(article["id"], self.plugin._tasks, "自领被拒后不能取消超时指派任务")
        await self.expire(article)
        self.assertEqual((article["status"], article["reviewer"]), (core.ASSIGNED, B))

    async def test_typed_title_wins_over_file_name(self):
        await self.restart(auto_file_dispatch=False)
        await self.hear("", AUTHOR, name="甲", mid="f1", segments=[harness.file_segment("最终版.docx")])
        await self.submit(text="@审核：《量子力学》")
        (article,) = self.articles()
        self.assertEqual((article["title"], article["file_name"]), ("《量子力学》", "最终版.docx"))

    async def test_pure_extension_filename_falls_back_to_unnamed(self):
        await self.hear("", AUTHOR, name="甲", mid="f1", segments=[harness.file_segment(".docx")])
        await self.submit()
        (article,) = self.articles()
        self.assertEqual((article["title"], article["title_from"]), ("未命名稿件", "none"))

    async def test_file_sent_after_trigger_is_attached(self):
        await self.submit()
        self.assertEqual(self.articles()[0]["title"], "未命名稿件")
        await self.hear("", AUTHOR, name="甲", mid="f2", segments=[harness.file_segment("科普第2期.pdf")])
        article = self.articles()[0]
        self.assertEqual((article["title"], article["source"]), ("科普第2期", "file"))
        self.assertEqual(self.host.kv["srtb_plugin_review_board:state"]["articles"][article["id"]]["title"], "科普第2期")

    async def test_other_authors_file_is_not_used(self):
        await self.restart(auto_file_dispatch=False)
        await self.hear("", B, name="乙", mid="f1", segments=[harness.file_segment("乙的稿.docx")])
        await self.submit()
        self.assertEqual(self.articles()[0]["title"], "未命名稿件")

    async def test_mention_form_of_the_trigger(self):
        event = await self.hear(" 审核 标题", AUTHOR, name="甲", segments=[harness.at(harness.BOT)], wake=True)
        self.assertTrue(event.is_stopped)
        self.assertEqual(self.articles()[0]["title"], "标题")
        # @机器人 聊天不算触发。
        event = await self.hear("这篇审核得怎么样", AUTHOR, name="甲", segments=[harness.at(harness.BOT)], wake=True)
        self.assertFalse(event.is_stopped)
        # 引用回复机器人消息写「审核 通过」不算触发。
        event = await self.hear(
            "审核 通过",
            B,
            name="乙",
            segments=[{"type": "reply", "data": {"id": "bot-msg"}}, harness.at(harness.BOT)],
            wake=True,
        )
        self.assertFalse(event.is_stopped)
        # 句尾 @机器人 不算触发。
        event = await self.hear(
            "审核 一下",
            B,
            name="乙",
            segments=[{"type": "text", "data": {"text": "审核 一下 "}}, harness.at(harness.BOT)],
            wake=True,
        )
        self.assertFalse(event.is_stopped)
        # self_id 未知时，@其他人 不能触发。
        self.host.platform_.self_id = ""
        event = await self.hear("审核 没问题", B, name="乙", segments=[harness.at(D)], wake=True)
        self.assertFalse(event.is_stopped)
        self.assertEqual(len(self.articles()), 1)

    async def test_chatter_and_revisions_are_ignored(self):
        await self.submit()
        event = await self.hear("你直接@审核就行了", B, name="乙")
        self.assertFalse(event.is_stopped)
        event = await self.hear("谁来认领一下", B, name="乙")
        self.assertFalse(event.is_stopped)
        self.assertEqual(len(self.articles()), 1)

        for text in ("@审核 修改稿", "@审核《二稿》", "@审核 终版终稿"):
            event = await self.submit(text=text)
            self.assertTrue(event.is_stopped)
        self.assertEqual(len(self.articles()), 1)
        self.assertIn("没有登记为新稿件", self.replies()[-1])

    async def test_revision_trigger_file_does_not_leak_to_next_article(self):
        await self.hear(
            "@审核 修改稿",
            AUTHOR,
            name="甲",
            segments=[harness.file_segment("改稿v2.docx")],
        )
        await self.submit(text="@审核")
        (article,) = self.articles()
        self.assertEqual((article["title"], article["file_name"]), ("未命名稿件", ""))

    async def test_redelivered_message_registers_once_and_stops_event(self):
        await self.submit(mid="same")
        event = await self.submit(mid="same")  # 同一条消息被协议端重发
        self.assertTrue(event.is_stopped)
        self.assertEqual((len(self.articles()), len(self.replies())), (1, 1))

    async def test_redelivered_trigger_after_restart_registers_once(self):
        await self.submit(mid="same")
        self.clear_sent()
        await self.restart()
        event = await self.submit(mid="same")
        self.assertTrue(event.is_stopped)
        self.assertEqual((len(self.articles()), len(self.replies())), (1, 0))

    async def test_reused_message_id_after_replay_window_is_not_dropped(self):
        await self.submit(text="@审核 旧稿", mid="reused-id")
        old_time = core.now(self.plugin._zone) - timedelta(seconds=core.REPLAY_WINDOW_SECONDS + 120)
        article = self.articles()[0]
        article["time"] = core.stamp(old_time)
        state = self.host.kv["srtb_plugin_review_board:state"]
        state["articles"][article["id"]]["time"] = article["time"]
        handled = self.host.kv["srtb_plugin_review_board:handled"]
        handled["buckets"]["submit"][core.action_key("submit", harness.ADAPTER, harness.GROUP, "reused-id")] = (
            old_time.timestamp()
        )

        await self.restart()
        self.clear_sent()
        event = await self.submit(text="@审核 新稿", mid="reused-id")
        self.assertTrue(event.is_stopped)
        self.assertEqual([a["title"] for a in self.articles()], ["旧稿", "新稿"])
        self.assertIn("新稿件 #2：《新稿》", self.replies()[-1])

    async def test_disabled_group_ignores_everything(self):
        await self.restart(groups=["20002"])
        event = await self.submit()
        self.assertFalse(event.is_stopped)
        self.assertEqual(self.articles(), [])

    async def test_disabled_group_does_not_assign_after_reload(self):
        await self.restart(reviewers=REVIEWERS)
        await self.submit()
        article = self.articles()[0]
        self.clear_sent()
        await self.restart(groups=["20002"], reviewers=REVIEWERS)
        self.assertEqual(self.plugin._tasks, {})
        await self.plugin._assign(article["id"])
        self.assertEqual(self.articles()[0]["status"], core.OPEN)
        self.assertEqual(self.sent_groups(), [])

    # 超时指派 -------------------------------------------------------------------

    async def test_timeout_rotates_through_the_order_and_really_mentions(self):
        await self.restart(reviewers=REVIEWERS)

        await self.submit(user=B, name="乙")  # 轮到乙，但乙是笔者，跳过
        self.clear_sent()
        first = self.articles()[0]
        await self.expire(first)
        self.assertEqual(
            (first["status"], first["reviewer"], first["reviewer_name"], first["via"]),
            (core.ASSIGNED, C, "丙", core.VIA_ASSIGN),
        )

        (params,) = self.sent_groups()
        self.assertEqual(params["group_id"], int(harness.GROUP))
        self.assertEqual(params["message"][0], {"type": "at", "data": {"qq": C}})
        self.assertIn(
            "《未命名稿件》（#1，笔者：乙）30 分钟内无人认领，按顺序由你审核",
            params["message"][1]["data"]["text"],
        )
        self.assertEqual(self.replies(), [])  # 真 @ 发出去了，不再发纯文本

        await self.submit(user=D, name="丁")
        await self.expire(self.articles()[-1])
        self.assertEqual(self.articles()[-1]["reviewer"], AUTHOR)  # 顺序里的下一位

        await self.submit(user=D, name="丁")
        await self.expire(self.articles()[-1])
        self.assertEqual(self.articles()[-1]["reviewer"], B)  # 游标绕回
        self.assertEqual(self.plugin._board.cursor[core.scope_key(harness.ADAPTER, harness.GROUP)], 1)

    async def test_disconnected_platform_defers_forced_assignment(self):
        await self.restart(reviewers=REVIEWERS)
        await self.submit()
        article = self.articles()[0]
        self.clear_sent()
        self.host.platform_.status = "connecting"
        retry = await self.plugin._assign(article["id"])
        self.assertEqual(retry, 30)
        self.assertEqual(article["status"], core.OPEN)
        self.assertEqual(self.sent_groups(), [])
        self.assertEqual(self.plugin._board.cursor.get(core.scope_key(harness.ADAPTER, harness.GROUP), 0), 0)

        self.host.platform_.status = "connected"
        retry = await self.plugin._assign(article["id"], attempt=1)
        self.assertIsNone(retry)
        self.assertEqual((article["status"], article["reviewer"]), (core.ASSIGNED, B))
        self.assertEqual(len(self.sent_groups()), 1)

    async def test_unknown_reviewer_gets_the_group_card_name(self):
        self.host.platform_.members[(int(harness.GROUP), int(C))] = {"card": "小丙", "role": "member"}
        await self.restart(reviewers=[{"__template_key": "reviewer", "qq": C, "name": ""}])
        await self.submit(user=D, name="丁")
        await self.expire(self.articles()[0])
        self.assertEqual(self.articles()[0]["reviewer_name"], "小丙")

    async def test_claim_beats_the_deadline(self):
        await self.restart(reviewers=REVIEWERS)
        await self.submit()
        await self.hear("认领", D, name="丁")
        self.clear_sent()
        await self.plugin._assign(self.articles()[0]["id"])
        self.assertEqual((self.articles()[0]["reviewer"], self.sent_groups()), (D, []))

    async def test_nobody_to_assign_keeps_it_open(self):
        await self.submit()
        self.clear_sent()
        await self.expire(self.articles()[0])
        self.assertEqual(self.articles()[0]["status"], core.OPEN)
        (text,) = self.replies()
        self.assertIn("没有可指派的审核人", text)
        self.assertEqual(self.sent_groups(), [])

    async def test_failed_mention_falls_back_to_plain_text(self):
        self.host.platform_.fail_send = True
        await self.restart(reviewers=REVIEWERS)
        await self.submit()
        self.clear_sent()
        await self.expire(self.articles()[0])
        (text,) = self.replies()
        self.assertTrue(text.startswith("@乙 《未命名稿件》（#1，笔者：甲）"), text)

    async def test_reload_keeps_articles_and_deadlines(self):
        await self.restart(reviewers=REVIEWERS)
        await self.submit()
        await self.hear("认领", D, name="丁")
        await self.submit(text="@审核 第二篇")
        first_id = self.articles()[0]["id"]
        await self.restart(reviewers=REVIEWERS)
        statuses = [(a["n"], a["status"], a["reviewer"]) for a in self.articles()]
        self.assertEqual(statuses, [(1, core.CLAIMED, D), (2, core.OPEN, "")])
        self.assertEqual(list(self.plugin._tasks), [self.articles()[1]["id"]])
        await self.submit(mid=f"m{next(self.ids)}")  # 重启后编号接着排
        self.assertEqual(self.articles()[-1]["n"], 3)
        self.assertNotIn(first_id, self.plugin._tasks)

    # 指令 -----------------------------------------------------------------------

    async def test_group_name_alone_lists_subcommands(self):
        handled, replies = await self.command("/审核", B)
        self.assertTrue(handled)
        self.assertIn("/审核 统计 [month]", "\n".join(replies))
        self.assertIn("/审核 撤回 [n:int]", "\n".join(replies))

    async def test_stats_todo_done_reassign_withdraw(self):
        self.host.platform_.members[(int(harness.GROUP), int(C))] = {"card": "丙", "role": "member"}
        await self.submit()  # #1 甲
        await self.hear("认领", B, name="乙")
        await self.submit(user=B, name="乙", text="@审核 乙的稿")  # #2 乙
        await self.submit(user=D, name="丁", text="@审核 丁的稿")  # #3 丁
        self.clear_sent()

        _, replies = await self.command("/审核 待办", B)
        (todo,) = replies
        self.assertIn("未完成的稿件（3）", todo)
        self.assertIn("#1《未命名稿件》 笔者 甲 → 审核 乙 · 已认领", todo)
        self.assertIn("#3《丁的稿》 笔者 丁 · 待认领，剩余 30 分钟", todo)

        _, replies = await self.command("/审核 统计", B)
        self.assertEqual(replies[0].split("\n"), [
            "📊 审核统计 · 全部（共 3 篇）",
            "乙：写稿 1，审核 1（认领 1／指派 0），已完成 0",
            "甲：写稿 1，审核 0（认领 0／指派 0），已完成 0",
            "丁：写稿 1，审核 0（认领 0／指派 0），已完成 0",
        ])
        _, replies = await self.command("/审核 统计 2099-01", B)
        self.assertEqual(replies, ["📊 2099-01 暂无稿件记录。"])
        _, replies = await self.command("/审核 统计 昨天", B)
        self.assertIn("YYYY-MM", replies[0])

        # 完成审核：审核人本人、笔者、群管理员可以，其他人不行。
        _, replies = await self.command("/审核 完成", C, name="丙")
        self.assertIn("你名下没有这样的稿件", replies[0])
        _, replies = await self.command("/审核 完成 1", C, name="丙")
        self.assertIn("只有这篇的审核人", replies[0])
        self.assertIn("机器人主人", replies[0])
        _, replies = await self.command("/审核 完成", B, name="乙")
        self.assertIn("✅ #1《未命名稿件》审核完成，审核人 乙。", replies[0])
        _, replies = await self.command("/审核 完成 2", AUTHOR, name="甲")
        self.assertIn("#2", replies[0])
        _, replies = await self.command("/审核 完成 1", AUTHOR, name="甲")
        self.assertIn("没有找到", replies[0])  # 已完成的不再出现在可完成列表里
        _, replies = await self.command("/审核 完成", B, name="乙")
        self.assertIn("没有这样的稿件", replies[0])

        # 改派：需要 @ 或 QQ 号；只有相关的人和群管理员可以。
        _, replies = await self.command("/审核 改派 3", B, name="乙")
        self.assertIn("用法", replies[0])
        _, replies = await self.command("/审核 改派 3", B, name="乙", segments=[harness.at(C)])
        self.assertIn("只有当前审核人", replies[0])
        self.host.platform_.members[(int(harness.GROUP), int(AUTHOR))] = {"card": "甲", "role": "admin"}
        _, replies = await self.command("/审核 改派 3", AUTHOR, name="甲", segments=[harness.at(C)])
        self.assertIn("✅ #3《丁的稿》改由 丙 审核。", replies[0])
        third = self.articles()[2]
        self.assertEqual((third["status"], third["reviewer"], third["via"]), (core.ASSIGNED, C, core.VIA_ASSIGN))
        _, replies = await self.command("/审核 改派 3 10002", B, name="乙")  # 自己接手算认领，注明原审核人
        self.assertEqual(replies[0], "✅ #3《丁的稿》改由 乙 审核（原审核人：丙）。")
        self.assertEqual((third["reviewer"], third["via"]), (B, core.VIA_CLAIM))
        _, replies = await self.command("/审核 完成", B, name="乙")
        self.assertIn("✅ #3《丁的稿》审核完成，审核人 乙。", replies[0])

        # 撤回：笔者撤回自己的；别人不行。
        _, replies = await self.command("/审核 撤回", B, name="乙")
        self.assertIn("已撤回 #2", replies[0])
        _, replies = await self.command("/审核 撤回 3", B, name="乙")
        self.assertIn("只有笔者本人", replies[0])
        self.assertIn("机器人主人", replies[0])
        _, replies = await self.command("/审核 撤回 1", B, name="乙")
        self.assertIn("只有群管理员", replies[0])
        _, replies = await self.command("/审核 待办", B)
        self.assertEqual(replies, ["📋 当前没有未完成的稿件。"])
        _, replies = await self.command("/审核 统计", B)
        self.assertEqual(
            replies[0].split("\n"),
            [
                "📊 审核统计 · 全部（共 2 篇）",
                "乙：写稿 0，审核 2（认领 2／指派 0），已完成 2",
                "甲：写稿 1，审核 0（认领 0／指派 0），已完成 0",
                "丁：写稿 1，审核 0（认领 0／指派 0），已完成 0",
            ],
        )

    async def test_withdraw_without_number_requires_number_when_multiple_active(self):
        await self.submit(text="@审核 第一篇")
        await self.submit(text="@审核 第二篇")
        self.clear_sent()
        _, replies = await self.command("/审核 撤回", AUTHOR, name="甲")
        self.assertIn("请指定编号", replies[0])
        self.assertEqual(len(self.articles()), 2)

    async def test_reassign_explicit_qq_wins_over_reply_mention_and_rejects_mixed_garbage(self):
        self.host.platform_.members[(int(harness.GROUP), int(C))] = {"card": "丙", "role": "member"}
        await self.submit()
        self.clear_sent()
        _, replies = await self.command(
            "/审核 改派 1 10003",
            AUTHOR,
            name="甲",
            segments=[{"type": "reply", "data": {"id": "other"}}, harness.at(D)],
            owner=True,
        )
        self.assertIn("改由 丙", replies[0])
        self.assertEqual(self.articles()[0]["reviewer"], C)

        _, replies = await self.command("/审核 改派 1 abc10002def", AUTHOR, name="甲", owner=True)
        self.assertIn("用法", replies[0])
        self.assertEqual(self.articles()[0]["reviewer"], C)

    async def test_reassign_to_the_author_is_refused(self):
        self.host.platform_.members[(int(harness.GROUP), int(C))] = {"card": "丙", "role": "admin"}
        await self.submit()
        self.clear_sent()
        _, replies = await self.command("/审核 改派 1", C, name="丙", segments=[harness.at(AUTHOR)])
        self.assertIn("笔者不能审核自己的稿件", replies[0])
        _, replies = await self.command("/审核 改派 99", C, name="丙", segments=[harness.at(B)])
        self.assertIn("没有找到编号 #99", replies[0])

    async def test_owner_and_group_admin_can_always_act(self):
        await self.submit()
        self.clear_sent()
        self.host.platform_.members[(int(harness.GROUP), int(C))] = {"card": "丙", "role": "owner"}
        _, replies = await self.command("/审核 撤回 1", C, name="丙")
        self.assertIn("已撤回 #1", replies[0])
        await self.submit()
        self.clear_sent()
        _, replies = await self.command("/审核 撤回 2", D, name="丁", owner=True)
        self.assertIn("已撤回 #2", replies[0])

    async def test_commands_outside_qq_groups_say_so(self):
        _, replies = await self.command("/审核 统计", B, group="")
        self.assertEqual(replies, ["审核看板只在 QQ 群里可用。"])
        await self.restart(groups=["20002"])
        _, replies = await self.command("/审核 统计", B)
        self.assertEqual(replies, ["这个群没有启用审核看板。"])

    async def test_wrong_usage_gets_the_framework_usage_line(self):
        _, replies = await self.command("/审核 完成 十二", B)
        self.assertEqual(replies, ["用法：/审核 完成 [n:int]"])

    async def test_todo_limit_and_exact_hour_format(self):
        await self.restart(claim_minutes=60)
        for index in range(32):
            await self.submit(text=f"@审核 稿件{index}")
        self.clear_sent()
        _, replies = await self.command("/审核 待办", B)
        text = replies[0]
        self.assertIn("剩余 1 小时", text)
        self.assertNotIn("1 小时 0 分", text)
        self.assertIn("……另有 2 篇未列出", text)

    async def test_stats_and_todo_use_updated_reviewer_display_name(self):
        await self.submit()
        await self.hear("认领", B, name="旧名")
        await self.restart(reviewers=[{"__template_key": "reviewer", "qq": B, "name": "新名"}])
        self.clear_sent()
        _, todo = await self.command("/审核 待办", B)
        _, stats = await self.command("/审核 统计", B)
        self.assertIn("审核 新名", todo[0])
        self.assertIn("新名：写稿 0", stats[0])

    # 回归 -----------------------------------------------------------------------

    async def test_late_file_is_marked_used_and_not_attached_to_another_article(self):
        await self.submit(text="@审核 第一篇")
        await self.hear(
            "",
            AUTHOR,
            name="甲",
            mid="file-late",
            segments=[harness.file_segment("科普第2期.pdf")],
        )
        first = self.articles()[0]
        self.assertEqual(first["file_message_id"], "file-late")

        await self.submit(text="@审核 第二篇")
        first, second = self.articles()
        self.assertEqual(first["file_name"], "科普第2期.pdf")
        self.assertEqual(second["file_name"], "")
        self.assertEqual(second["source"], "text")

    async def test_trigger_with_file_attaches_to_the_new_article_not_the_old_one(self):
        await self.submit(text="@审核 旧稿")
        event = await self.hear(
            "@审核 新稿",
            AUTHOR,
            name="甲",
            segments=[harness.file_segment("新稿.docx")],
        )
        old, new = self.articles()
        self.assertEqual(old["file_name"], "")
        self.assertEqual(new["file_name"], "新稿.docx")
        self.assertEqual(new["file_message_id"], event.message_id)

    async def test_quote_must_match_an_open_article_and_supports_file(self):
        await self.restart(auto_file_dispatch=False)
        await self.hear("", AUTHOR, name="甲", mid="f1", segments=[harness.file_segment("第一篇.docx")])
        await self.submit(text="@审核 第一篇", mid="t1")
        await self.submit(text="@审核 第二篇", mid="t2")
        first, second = self.articles()
        self.clear_sent()

        event = await self.hear(
            "认领",
            B,
            name="乙",
            segments=[{"type": "reply", "data": {"id": "not-an-article"}}],
        )
        self.assertTrue(event.is_stopped)
        (reply,) = self.replies()
        self.assertIn("不是当前待认领的稿件", reply)
        self.assertEqual([a["status"] for a in self.articles()], [core.OPEN, core.OPEN])

        # 引用群文件消息认领 #1
        event = await self.hear(
            "认领",
            B,
            name="乙",
            segments=[{"type": "reply", "data": {"id": "f1"}}],
        )
        self.assertTrue(event.is_stopped)
        self.assertEqual(first["reviewer"], B)

        # 再次引用已被认领的 #1 的触发消息，给出明确状态提示。
        event = await self.hear(
            "认领",
            C,
            name="丙",
            segments=[{"type": "reply", "data": {"id": "t1"}}],
        )
        self.assertTrue(event.is_stopped)
        self.assertIn("#1《第一篇》当前审核人为 乙（已认领）", self.replies()[-1])

        event = await self.hear("认领", C, name="丙")
        self.assertTrue(event.is_stopped)
        self.assertEqual(second["reviewer"], C)

    async def test_claim_chatter_without_open_articles_does_not_write_kv(self):
        event = await self.hear("认领", B, name="乙", mid="chatter-claim")
        self.assertFalse(event.is_stopped)
        self.assertEqual(self.host.kv, {})
        self.assertFalse(self.plugin._board.is_handled("claim:main:10001:chatter-claim"))

    async def test_quote_after_claim_and_done_still_reports_article_status(self):
        await self.submit(text="@审核 状态稿", mid="status-trigger")
        await self.hear("认领", B, name="乙")
        self.clear_sent()

        event = await self.hear(
            "认领",
            C,
            name="丙",
            segments=[{"type": "reply", "data": {"id": "status-trigger"}}],
        )
        self.assertTrue(event.is_stopped)
        self.assertIn("#1《状态稿》当前审核人为 乙（已认领）", self.replies()[-1])

        await self.command("/审核 完成", B, name="乙")
        self.clear_sent()
        event = await self.hear(
            "认领",
            C,
            name="丙",
            segments=[{"type": "reply", "data": {"id": "status-trigger"}}],
        )
        self.assertTrue(event.is_stopped)
        self.assertIn("#1《状态稿》已经审核完成", self.replies()[-1])

    async def test_save_failure_rolls_back_memory_state(self):
        original = self.host.kv_put

        async def fail_put(plugin, key, value):
            raise RuntimeError("disk full")

        self.host.kv_put = fail_put
        with self.assertRaises(RuntimeError):
            await self.plugin._submit(
                harness.message("@审核 失败稿", AUTHOR, mid="fail1", name="甲"),
                "@审核",
                "",
                core.now(self.plugin._zone),
            )
        self.assertEqual(self.articles(), [])
        self.assertFalse(self.plugin._board.is_handled(core.action_key("submit", harness.ADAPTER, harness.GROUP, "fail1")))
        self.assertNotIn(core.scope_key(harness.ADAPTER, harness.GROUP), self.plugin._board.seq)
        self.host.kv_put = original

    async def test_rpc_lookup_does_not_hold_global_lock(self):
        await self.submit(text="@审核 稿1")
        await self.hear("认领", B, name="乙")
        started = asyncio.Event()
        release = asyncio.Event()
        original_call = self.host.platform_.call

        async def slow_call(action, params):
            if action == "get_group_member_info":
                started.set()
                await release.wait()
                return {"card": "丙", "role": "member"}
            return await original_call(action, params)

        self.host.platform_.call = slow_call
        done_task = asyncio.create_task(self.command("/审核 完成 1", C, name="丙"))
        await asyncio.wait_for(started.wait(), timeout=2)
        # 锁未被占用：另一个提交必须能在 RPC 释放前立刻完成。
        await asyncio.wait_for(self.submit(text="@审核 并发稿"), timeout=1)
        self.assertEqual(len(self.articles()), 2)
        release.set()
        await done_task

    async def test_redelivered_claim_after_restart_is_ignored(self):
        await self.submit(text="@审核 第一篇")
        await self.submit(text="@审核 第二篇")
        await self.hear("认领", B, name="乙", mid="claim-once")
        self.assertEqual(self.articles()[1]["reviewer"], B)

        await self.restart()
        event = await self.hear("认领", B, name="乙", mid="claim-once")
        self.assertTrue(event.is_stopped)
        self.assertEqual(
            [(a["n"], a["status"], a["reviewer"]) for a in self.articles()],
            [(1, core.OPEN, ""), (2, core.CLAIMED, B)],
        )

    async def test_redelivered_file_after_restart_is_not_attached_to_another_article(self):
        await self.submit(text="@审核 第一篇")
        await self.hear(
            "", AUTHOR, name="甲", mid="file-once", segments=[harness.file_segment("补发.pdf")]
        )
        await self.submit(text="@审核 第二篇")

        await self.restart()
        await self.hear(
            "", AUTHOR, name="甲", mid="file-once", segments=[harness.file_segment("补发.pdf")]
        )
        self.assertEqual(self.articles()[1]["file_name"], "")

    async def test_self_reassign_preserves_assigned_via_and_stats(self):
        await self.restart(reviewers=REVIEWERS)
        await self.submit()
        article = self.articles()[0]
        await self.expire(article)
        self.assertEqual((article["status"], article["via"]), (core.ASSIGNED, core.VIA_ASSIGN))
        scope = core.scope_key(harness.ADAPTER, harness.GROUP)
        before = self.plugin._board.stats(scope)[B].copy()
        self.clear_sent()

        _, replies = await self.command("/审核 改派 1 10002", B, name="乙")
        self.assertIn("改由 乙", replies[0])
        after = self.plugin._board.stats(scope)[B]
        self.assertEqual(after, before)
        self.assertEqual((article["status"], article["via"]), (core.ASSIGNED, core.VIA_ASSIGN))

    async def test_bot_mention_is_not_used_as_reassign_target(self):
        self.host.platform_.members[(int(harness.GROUP), int(C))] = {"card": "丙", "role": "member"}
        await self.submit()
        self.clear_sent()
        _, replies = await self.command(
            "/审核 改派 1",
            AUTHOR,
            name="甲",
            segments=[harness.at(harness.BOT), harness.at(C)],
            owner=True,
        )
        self.assertIn("改由 丙", replies[0])
        self.assertEqual(self.articles()[0]["reviewer"], C)

    async def test_shorthand_trigger_finds_bot_even_when_another_mention_is_first(self):
        event = await self.hear(
            "审核 标题",
            AUTHOR,
            name="甲",
            segments=[harness.at(D), harness.at(harness.BOT)],
            wake=True,
        )
        self.assertTrue(event.is_stopped)
        self.assertEqual(self.articles()[0]["title"], "标题")

    async def test_adapters_do_not_share_message_ids_or_article_numbers(self):
        await self.hear("@审核 主适配器稿件", AUTHOR, name="甲", mid="same-across-adapters")
        event = await self.hear(
            "@审核 第二适配器稿件",
            AUTHOR,
            name="甲",
            mid="same-across-adapters",
            adapter="second",
        )
        self.assertTrue(event.is_stopped)
        main = self.articles()
        other = self.articles(adapter="second")
        self.assertEqual([(a["n"], a["title"]) for a in main], [(1, "主适配器稿件")])
        self.assertEqual([(a["n"], a["title"]) for a in other], [(1, "第二适配器稿件")])
        self.assertNotEqual(main[0]["id"], other[0]["id"])
        self.clear_sent()
        _, replies = await self.command("/审核 统计", B, adapter="second")
        self.assertIn("共 1 篇", replies[0])
        _, replies = await self.command("/审核 待办", B, adapter="second")
        self.assertIn("第二适配器稿件", replies[0])
        self.assertNotIn("主适配器稿件", replies[0])

    async def test_empty_and_punctuation_claim_words_fallback_matches_advertised_word(self):
        for bad_words in ([], ["!!!", "…"]):
            with self.subTest(bad_words=bad_words):
                await self.restart(claim_words=bad_words)
                self.clear_sent()
                await self.submit()
                self.assertIn("回复「认领」认领审核", self.replies()[-1])
                event = await self.hear("认领", B, name="乙")
                self.assertTrue(event.is_stopped)
                self.assertEqual(self.articles()[-1]["reviewer"], B)

    async def test_duplicate_reviewers_are_deduplicated(self):
        await self.restart(
            reviewers=[
                {"__template_key": "reviewer", "qq": B, "name": "乙"},
                {"__template_key": "reviewer", "qq": B, "name": "乙重复"},
                {"__template_key": "reviewer", "qq": C, "name": "丙"},
            ]
        )
        self.assertEqual(self.plugin._reviewers(), [(B, "乙"), (C, "丙")])

    async def test_v1_kv_state_migrates_and_remains_usable(self):
        await self.submit(text="@审核 旧稿")
        state = self.host.kv["srtb_plugin_review_board:state"]
        article = next(iter(state["articles"].values()))
        article.pop("scope")
        article["id"] = core.Board.key(harness.GROUP, article["n"])
        state["articles"] = {article["id"]: article}
        state["v"] = 1
        state["handled"] = ["submit:main:10001:legacy"]
        state["seq"] = {harness.GROUP: 5}
        state["cursor"] = {harness.GROUP: 0}
        self.host.kv.pop("srtb_plugin_review_board:handled", None)

        await self.restart()
        self.assertEqual(self.articles()[0]["scope"], core.scope_key(harness.ADAPTER, harness.GROUP))
        self.assertTrue(self.plugin._board.is_handled("submit:main:10001:legacy"))
        await self.submit(text="@审核 新稿")
        self.assertEqual([a["n"] for a in self.articles()], [1, 6])

    async def test_english_locale_rendering(self):
        from shiritaibot.i18n import set_instance_locale

        set_instance_locale("en")
        await self.submit(text="@审核 Hello")
        self.assertIn("New article #1: Hello", self.replies()[-1])
        _, replies = await self.command("/review todo", B)
        self.assertIn("Unfinished articles (1)", replies[0])

    async def test_admin_can_manage_authors_and_reviewers_roster(self):
        await self.restart(admins=[D])
        # 普通成员不能修改名单
        _, replies = await self.command("/审核 作者 添加 10001 甲", B, name="乙")
        self.assertIn("只有机器人主人、机器人管理员或群管理员", replies[0])

        # 配置的 bot 管理员可以添加作者和审核员
        _, replies = await self.command("/审核 作者 添加 10001 甲", D, name="丁")
        self.assertIn("已添加到文章作者名单：甲", replies[0])
        _, replies = await self.command("/审核 审核员 添加 10002 乙", D, name="丁")
        self.assertIn("已添加到审核员名单：乙", replies[0])
        _, replies = await self.command("/审核 审核员 添加 10003 丙", D, name="丁")
        self.assertIn("已添加到审核员名单：丙", replies[0])

        # 所有人可查看列表
        _, replies = await self.command("/审核 作者", B, name="乙")
        self.assertIn("1. 甲 (10001)", replies[0])
        _, replies = await self.command("/审核 审核员", B, name="乙")
        self.assertIn("1. 乙 (10002)", replies[0])
        self.assertIn("2. 丙 (10003)", replies[0])

        # 重启后自定义名单依然生效，且超时指派按自定义审核员顺序执行
        await self.restart(admins=[D])
        await self.submit(text="@审核 专题一")
        self.clear_sent()
        await self.expire(self.articles()[0])
        self.assertEqual(self.articles()[0]["reviewer"], B)

        # 移除与清空
        _, replies = await self.command("/审核 审核员 删除 10002", D, name="丁")
        self.assertIn("已从审核员名单移除：乙", replies[0])
        _, replies = await self.command("/审核 作者 清空", D, name="丁")
        self.assertIn("已清空本群文章作者名单", replies[0])

    async def test_admin_register_and_set_author(self):
        await self.restart(admins=[D], reviewers=REVIEWERS)
        # 非管理员不可登记
        _, replies = await self.command("/审核 登记 10001 新专题", B, name="乙")
        self.assertIn("只有机器人主人、机器人管理员或群管理员", replies[0])

        # 管理员指定作者 + 审核员直接登记并 @ 审核员
        _, replies = await self.command(
            "/审核 登记 新专题",
            D,
            name="丁",
            segments=[harness.at(AUTHOR), harness.at(B)],
        )
        self.assertEqual(replies, [])
        sent = self.sent_groups()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["message"][0], {"type": "at", "data": {"qq": B}})
        (article,) = self.articles()
        self.assertEqual((article["author"], article["reviewer"], article["status"], article["title"]), (AUTHOR, B, core.ASSIGNED, "新专题"))

        # 管理员修改作者，禁止改成当前审核人
        _, replies = await self.command(f"/审核 改作者 1 {B}", D, name="丁")
        self.assertIn("新作者不能和当前审核人相同", replies[0])
        _, replies = await self.command(f"/审核 改作者 1 {C}", D, name="丁")
        self.assertIn("作者已由", replies[0])
        self.assertEqual(self.articles()[0]["author"], C)

        # 管理员仅指定作者登记 -> 开放认领
        _, replies = await self.command(f"/审核 登记 {AUTHOR} 开放认领稿", D, name="丁")
        self.assertIn("新稿件 #2：《开放认领稿》", replies[0])
        self.assertEqual(self.articles()[1]["status"], core.OPEN)

    async def test_auto_file_compare_dispatch_and_author_filter(self):
        await self.restart(reviewers=REVIEWERS, admins=[D])
        # 限定作者名单为 AUTHOR
        await self.command(f"/审核 作者 添加 {AUTHOR} 甲", D, name="丁")
        self.clear_sent()

        # 非作者发文档不自动登记
        await self.hear("", B, name="乙", mid="f0", segments=[harness.file_segment("非作者文档.docx")])
        self.assertEqual(self.articles(), [])
        self.assertEqual(self.replies(), [])

        # 非文档文件（zip）不自动登记
        await self.hear("", AUTHOR, name="甲", mid="f_zip", segments=[harness.file_segment("配图素材.zip")])
        self.assertEqual(self.articles(), [])

        # 作者发新文档 -> 自动登记并公告开放认领，超时按审核顺序指派
        event = await self.hear("", AUTHOR, name="甲", mid="f1", segments=[harness.file_segment("科普第1期.docx")])
        self.assertTrue(event.is_stopped)
        (announce,) = self.replies()
        self.assertIn("检测到新稿件 #1：《科普第1期》", announce)
        self.assertEqual(self.articles()[0]["status"], core.OPEN)

        # 再发同题修改稿 -> 自动比对归并，不重复派发
        event2 = await self.hear(
            "", AUTHOR, name="甲", mid="f2", segments=[harness.file_segment("科普第1期-修改稿v2.docx")]
        )
        self.assertTrue(event2.is_stopped)
        self.assertEqual(len(self.articles()), 1)
        self.assertIn("科普第1期-修改稿v2.docx", self.articles()[0]["revisions"])
        (merged_reply,) = self.replies()
        self.assertIn("已自动归并，未重复派发", merged_reply)

        # 超时自动派发给审核员乙
        await self.expire(self.articles()[0])
        self.assertEqual(self.articles()[0]["reviewer"], B)

    async def test_forward_and_llm_filter_distinguish_non_review_content(self):
        await self.restart(reviewers=REVIEWERS)
        # 1. 规则过滤：转发消息段、外链、转发关键词均不登记
        await self.hear(
            "转自公众号的一篇好文",
            AUTHOR,
            name="甲",
            mid="fwd1",
            segments=[harness.file_segment("行业观察.docx")],
        )
        await self.hear(
            "https://mp.weixin.qq.com/s/test123",
            AUTHOR,
            name="甲",
            mid="fwd2",
            segments=[harness.file_segment("参考文章.pdf")],
        )
        await self.hear(
            "",
            AUTHOR,
            name="甲",
            mid="fwd3",
            segments=[{"type": "forward", "data": {"id": "99"}}, harness.file_segment("转发合集.docx")],
        )
        self.assertEqual(self.articles(), [])

        # 手动 @审核 带转发链接也会被拦截提示
        await self.submit(text="@审核 https://example.com/repost")
        self.assertEqual(self.articles(), [])
        self.assertIn("疑似转发或非原创内容", self.replies()[0])

        # 2. 轻模型判定为转发/非审核 -> 跳过；判定为原创稿件 -> 自动登记
        async def fake_llm(prompt, messages, system, route):
            if "活动通知" in prompt:
                return '{"review": false, "reason": "行政通知非审稿"}'
            return '{"review": true, "reason": "原创待审稿件"}'

        self.host.llm_handler = fake_llm
        await self.hear("", AUTHOR, name="甲", mid="llm1", segments=[harness.file_segment("活动通知.docx")])
        self.assertEqual(self.articles(), [])

        await self.hear("", AUTHOR, name="甲", mid="llm2", segments=[harness.file_segment("前沿科普专栏.docx")])
        self.assertEqual(len(self.articles()), 1)
        self.assertEqual(self.articles()[0]["title"], "前沿科普专栏")

    async def test_claim_by_quoting_bot_reminder_untracked_file_or_number(self):
        # 场景 1：引用机器人发的超时提醒消息回复「@机器人 认领」
        await self.submit(text="@审核 《风是如何产生的》")
        self.clear_sent()
        self.host.platform_.messages[1064921138] = {
            "message": [
                {
                    "type": "text",
                    "data": {"text": "⚠️ #1《风是如何产生的》已超过 30 分钟无人认领，请回复「认领」认领。"},
                }
            ]
        }
        event = await self.hear(
            " 认领",
            B,
            name="星海中的蓝玫瑰",
            segments=[{"type": "reply", "data": {"id": "1064921138"}}, harness.at(harness.BOT)],
            wake=True,
        )
        self.assertTrue(event.is_stopped)
        self.assertEqual(self.articles()[0]["reviewer"], B)
        self.assertIn("已由 星海中的蓝玫瑰 认领审核", self.replies()[0])

        # 场景 2：引用群文件卡片（file_message_id 未记录）回复「认领」
        await self.submit(text="@审核 《云是如何形成的》")
        self.clear_sent()
        self.host.platform_.messages[200001] = {
            "message": [{"type": "file", "data": {"file": "云是如何形成的.docx"}}]
        }
        event2 = await self.hear(
            "认领",
            C,
            name="丙",
            segments=[{"type": "reply", "data": {"id": "200001"}}],
        )
        self.assertTrue(event2.is_stopped)
        self.assertEqual(self.articles()[1]["reviewer"], C)

        # 场景 3：直接回复「认领 #3」
        await self.submit(text="@审核 《雨是如何降落的》")
        self.clear_sent()
        event3 = await self.hear("认领 #3", D, name="丁")
        self.assertTrue(event3.is_stopped)
        self.assertEqual(self.articles()[2]["reviewer"], D)


class ManifestTests(unittest.TestCase):
    def test_manifest_loads_and_defaults_validate(self):
        harness.bootstrap()
        from jsonschema import Draft202012Validator

        from shiritaibot.plugin.core.manifest import read_manifest

        entry = read_manifest(PLUGIN)
        self.assertEqual(entry["error"], "")
        self.assertEqual(entry["version"], "0.1.1")
        Draft202012Validator(entry["settings_schema"]).validate(entry["defaults"])

    def test_every_key_in_code_exists_in_both_locales_and_placeholders_match(self):
        source = (PLUGIN / "main.py").read_text(encoding="utf-8")
        used = set(re.findall(r'self\.t\(\s*"(\w+)"', source))
        used |= set(re.findall(r'hint="(\w+)"', source))  # _locate 的提示键
        used |= {
            "howClaimed",
            "howAssigned",
            "submitAnnounce",
            "submitAnnounceFree",
            "autoSubmitAnnounce",
            "autoSubmitAnnounceFree",
            "reviewersEmpty",
            "reviewersHeader",
            "reviewersUsage",
            "reviewersCleared",
            "reviewersAdded",
            "reviewersRemoved",
        }
        catalogs = {}
        for locale in ("zh-CN", "en"):
            with open(PLUGIN / "locales" / f"{locale}.json", encoding="utf-8") as handle:
                catalogs[locale] = json.load(handle)
            keys = set(catalogs[locale])
            self.assertFalse(used - keys, f"{locale} 缺少 {used - keys}")
            self.assertFalse(keys - used, f"{locale} 多出未使用 {keys - used}")
        placeholders = lambda text: set(re.findall(r"\{(\w+)\}", text))
        for key, zh_text in catalogs["zh-CN"].items():
            self.assertEqual(
                placeholders(zh_text),
                placeholders(catalogs["en"][key]),
                f"{key} 占位符在中英文间不一致",
            )


if __name__ == "__main__":
    unittest.main()
