"""core.py 的纯逻辑测试。"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from srtb_plugin_review_board import core  # noqa: E402

WORDS = ["@审核"]


class TriggerTests(unittest.TestCase):
    def test_message_must_start_with_trigger(self):
        self.assertEqual(core.match_trigger("  @审核 《标题》  ", WORDS, False), "@审核")
        self.assertEqual(core.match_trigger("@审核", WORDS, False), "@审核")
        # 聊天里提到触发词、@全体成员认领这种老习惯，都不登记。
        self.assertEqual(core.match_trigger("你直接@审核就行了", WORDS, False), "")
        self.assertEqual(core.match_trigger("@全体成员 这篇谁来认领审核", WORDS, False), "")
        self.assertEqual(core.match_trigger("审核", WORDS, False), "")

    def test_mention_form_drops_the_at_sign(self):
        self.assertEqual(core.match_trigger(" 审核 标题", WORDS, True), "审核")
        self.assertEqual(core.match_trigger("这篇审核得怎么样", WORDS, True), "")
        self.assertEqual(core.match_trigger(" 审核 标题", WORDS, False), "")

    def test_blank_words_are_ignored(self):
        self.assertEqual(core.match_trigger("  ", ["", "  "], False), "")
        self.assertEqual(core.match_trigger("投稿", ["投稿"], False), "投稿")

    def test_trigger_requires_a_word_boundary(self):
        self.assertEqual(core.match_trigger("@审核员 这份材料请看一下", WORDS, False), "")
        self.assertEqual(core.match_trigger("审核员 这份材料请看一下", WORDS, True), "")
        self.assertEqual(core.match_trigger("@审核：《标题》", WORDS, False), "@审核")
        self.assertEqual(core.match_trigger("@审核《标题》", WORDS, False), "@审核")
        self.assertEqual(core.match_trigger("审核《标题》", WORDS, True), "审核")
        self.assertEqual(core.match_trigger("投稿了", ["投稿"], False), "")


class TitleTests(unittest.TestCase):
    def test_text_after_trigger(self):
        self.assertEqual(core.title_from_text("@审核：《量子力学》", "@审核"), "《量子力学》")
        self.assertEqual(core.title_from_text("@审核 - 标题\n第二行不算", "@审核"), "标题")
        self.assertEqual(core.title_from_text("@审核", "@审核"), "")
        self.assertEqual(core.title_from_text("@审核 ：，。", "@审核"), "")
        self.assertEqual(core.title_from_text("@审核 " + "长" * 60, "@审核"), "长" * core.TITLE_MAX)
        # 只剥离完整包裹整个标题的外层括号，不破坏正文内部或并列括号。
        self.assertEqual(core.title_from_text("@审核 函数 f(x)", "@审核"), "函数 f(x)")
        self.assertEqual(core.title_from_text("@审核 【专题】第一期", "@审核"), "【专题】第一期")
        self.assertEqual(core.title_from_text("@审核 (2026) 年报", "@审核"), "(2026) 年报")
        self.assertEqual(core.title_from_text("@审核 科普（二）", "@审核"), "科普（二）")
        self.assertEqual(core.title_from_text("@审核 (科普第1期)", "@审核"), "科普第1期")
        self.assertEqual(core.title_from_text("@审核 (a) (b)", "@审核"), "(a) (b)")
        self.assertEqual(core.title_from_text("@审核 ((嵌套))", "@审核"), "嵌套")
        self.assertEqual(core.title_from_text("@审核 ()", "@审核"), "")
        self.assertEqual(core.title_from_text("@审核 (  )", "@审核"), "")

    def test_file_name_fallbacks(self):
        self.assertEqual(core.file_name({"name": "a.docx"}), "a.docx")
        self.assertEqual(core.file_name({"file_name": "b.pdf", "file": "x"}), "b.pdf")
        self.assertEqual(core.file_name({"file": "c.md"}), "c.md")
        # 只有文件 id 时不当文件名。
        self.assertEqual(core.file_name({"file": "ABCDEF0123456789", "file_id": "ABC"}), "")

    def test_file_title(self):
        self.assertEqual(core.file_title("C:\\Users\\x\\科普 第3期.docx"), "科普 第3期")
        self.assertEqual(core.file_title("/tmp/a/b.PDF"), "b")
        self.assertEqual(core.file_title("公文.ofd"), "公文")
        self.assertEqual(core.file_title("表格.et"), "表格")
        self.assertEqual(core.file_title("讲义.epub"), "讲义")
        self.assertEqual(core.file_title("论文.tex"), "论文")
        self.assertEqual(core.file_title("归档.zip"), "归档")
        self.assertEqual(core.file_title(".docx"), "")
        self.assertEqual(core.file_title("noext"), "noext")
        self.assertEqual(core.file_title(""), "")

    def test_attachment_only_counts_group_files(self):
        parts = [{"type": "file", "data": {"file": "x.docx"}}, {"type": "text", "data": {"text": "hi"}}]
        self.assertEqual(core.attachment(parts), "x.docx")
        self.assertEqual(core.attachment([{"type": "image", "data": {"file": "a.png"}}]), "")
        self.assertEqual(core.attachment([{"type": "forward", "data": {"id": "1"}}]), "")
        self.assertEqual(core.attachment([]), "")
        self.assertEqual(core.attachment(None), "")


class ClaimTests(unittest.TestCase):
    def test_whole_message_must_be_a_claim_word(self):
        words = ["认领", "我认领"]
        self.assertTrue(core.match_claim("认领", words))
        self.assertTrue(core.match_claim(" 认领！", words))
        self.assertTrue(core.match_claim("我 认领。", words))
        self.assertFalse(core.match_claim("谁来认领一下", words))
        self.assertFalse(core.match_claim("认领这篇", words))
        self.assertFalse(core.match_claim("", words))
        self.assertFalse(core.match_claim("认领", []))

    def test_revision_word(self):
        words = ["修改稿", "二稿"]
        self.assertEqual(core.revision_word("@审核 二稿", words), "二稿")
        self.assertEqual(core.revision_word("@审核 新稿", words), "")
        self.assertEqual(core.revision_word("@二稿 新稿", words, trigger="@二稿"), "")
        self.assertEqual(core.revision_word("@二稿 二稿", words, trigger="@二稿"), "二稿")

    def test_mentions_can_exclude_bot_and_read_every_target(self):
        segments = [
            {"type": "at", "data": {"qq": "10002"}},
            {"type": "at", "data": {"qq": "all"}},
            {"type": "at", "data": {"qq": "99999"}},
            {"type": "at", "data": "broken"},
        ]
        self.assertEqual(core.mentioned_qs(segments), ["10002", "99999"])
        self.assertEqual(core.mentioned_qq(segments), "10002")
        self.assertEqual(core.mentioned_qq(segments, exclude=("10002",)), "99999")
        self.assertEqual(core.mentioned_qq(segments, exclude=("10002", "10002", "99999")), "")


class AutoCompareAndFilterTests(unittest.TestCase):
    def test_doc_extension_filter(self):
        self.assertEqual(core.file_extension("科普第1期.DOCX"), "docx")
        self.assertEqual(core.file_extension(".docx"), "")
        self.assertEqual(core.file_extension("noext"), "")
        self.assertTrue(core.is_doc_file("科普第1期.docx"))
        self.assertTrue(core.is_doc_file("草稿.PDF"))
        self.assertFalse(core.is_doc_file("截图.png"))
        self.assertFalse(core.is_doc_file("素材包.zip"))
        self.assertTrue(core.is_doc_file("讲义.tex", ["tex", "md"]))
        self.assertFalse(core.is_doc_file("科普.docx", ["tex", "md"]))

    def test_forward_reason_detects_segments_urls_and_keywords(self):
        kws = ["转发", "转自", "公众号"]
        self.assertEqual(
            core.forward_reason("正常文本", "文章.docx", [{"type": "forward", "data": {"id": "1"}}], kws),
            "forward_segment",
        )
        self.assertEqual(
            core.forward_reason("看看这篇 https://mp.weixin.qq.com/s/abc", "文章.docx", [], kws),
            "url",
        )
        self.assertEqual(core.forward_reason("转自某公众号的好文", "文章.docx", [], kws), "转自")
        self.assertEqual(core.forward_reason("", "公众号合集.docx", [], kws), "公众号")
        self.assertEqual(core.forward_reason("这是我新写的初稿", "量子科普.docx", [], kws), "")

    def test_normalize_and_match_existing_article(self):
        self.assertEqual(core.normalize_title("科普第1期-修改稿v2.docx"), "科普第1期")
        self.assertEqual(core.normalize_title("科普第1期 (1).pdf"), "科普第1期")
        self.assertEqual(core.normalize_title("科普第1期_20261225_终稿.docx"), "科普第1期")

        articles = [
            {"n": 1, "title": "科普第1期", "file_name": "科普第1期.docx", "author": "10001"},
            {"n": 2, "title": "深度学习入门指南", "file_name": "深度学习入门指南.docx", "author": "10002"},
        ]
        matched, reason = core.match_existing_article(articles, "科普第1期.docx", author="10001")
        self.assertEqual((matched["n"], reason), (1, "same_file"))

        matched, reason = core.match_existing_article(articles, "科普第1期-修改稿v2.docx", author="10001")
        self.assertEqual((matched["n"], reason), (1, "same_title"))

        matched, reason = core.match_existing_article(articles, "深度学习入门指南精修.docx", author="10002")
        self.assertEqual((matched["n"], reason), (2, "similar_title"))

        matched, reason = core.match_existing_article(articles, "完全不同的新专题.docx", author="10001")
        self.assertIsNone(matched)
        self.assertEqual(reason, "")

    def test_board_roster_roundtrip_and_snapshot(self):
        board = core.Board()
        self.assertTrue(board.add_author("main:10001", "10001", "甲"))
        self.assertFalse(board.add_author("main:10001", "10001", "甲"))
        self.assertTrue(board.add_reviewer("main:10001", "10002", "乙"))

        snap = board.snapshot()
        self.assertTrue(board.remove_author("main:10001", "10001"))
        self.assertEqual(board.authors["main:10001"], [])
        board.restore(snap)
        self.assertEqual(board.authors["main:10001"], [{"qq": "10001", "name": "甲"}])

        reloaded = core.Board(board.dump_state())
        self.assertEqual(reloaded.authors["main:10001"], [{"qq": "10001", "name": "甲"}])
        self.assertEqual(reloaded.reviewers["main:10001"], [{"qq": "10002", "name": "乙"}])

    def test_parse_claim_supports_article_number_and_quote_hints(self):
        words = ["认领", "我认领"]
        self.assertEqual(core.parse_claim("认领", words), (True, 0))
        self.assertEqual(core.parse_claim("认领 #1", words), (True, 1))
        self.assertEqual(core.parse_claim("认领 12！", words), (True, 12))
        self.assertEqual(core.parse_claim("#3 我认领", words), (True, 3))
        self.assertEqual(core.parse_claim("星海中的蓝玫瑰认领了", words), (False, 0))
        self.assertEqual(core.parse_claim("谁来认领一下", words), (False, 0))

        num, fname, titles = core.extract_quote_hints(
            {
                "message": [
                    {
                        "type": "text",
                        "data": {"text": "⚠️ #1《风是如何产生的》已超过 30 分钟无人认领，请回复「认领」认领。"},
                    }
                ]
            }
        )
        self.assertEqual((num, fname, titles), (1, "", ["风是如何产生的"]))

        num2, fname2, titles2 = core.extract_quote_hints(
            {"message": [{"type": "file", "data": {"file": "风是如何产生的.docx"}}]}
        )
        self.assertEqual((num2, fname2, titles2), (0, "风是如何产生的.docx", []))

    def test_quoted_message_skips_empty_and_malformed_segments(self):
        segments = [
            {"type": "reply", "data": "broken"},
            {"type": "reply", "data": {"id": ""}},
            {"type": "reply", "data": {"id": "m42"}},
        ]
        self.assertEqual(core.quoted_message(segments), "m42")

    def test_leading_mentions_bot_avoids_false_positives(self):
        at_bot = {"type": "at", "data": {"qq": "99999"}}
        at_other = {"type": "at", "data": {"qq": "10002"}}
        self.assertTrue(core.leading_mentions_bot([at_bot, {"type": "text", "data": {"text": " 审核"}}], "99999"))
        self.assertTrue(core.leading_mentions_bot([at_other, at_bot, {"type": "text", "data": {"text": " 审核"}}], "99999"))
        self.assertTrue(core.leading_mentions_bot([{"type": "file", "data": {"file": "a.docx"}}, at_bot], "99999"))
        # 句尾 @机器人、引用回复机器人、self_id 未知时均不触发省略 @ 的简写。
        self.assertFalse(core.leading_mentions_bot([{"type": "text", "data": {"text": "审核 一下 "}}, at_bot], "99999"))
        self.assertFalse(core.leading_mentions_bot([{"type": "reply", "data": {"id": "a1"}}, at_bot], "99999"))
        self.assertFalse(core.leading_mentions_bot([at_other], ""))


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 22, 16, 40, tzinfo=timezone.utc)

    def test_month_scope(self):
        self.assertIsNone(core.month_scope("", self.now))
        self.assertIsNone(core.month_scope("全部", self.now))
        self.assertEqual(core.month_scope("本月", self.now), "2026-12")
        self.assertEqual(core.month_scope("上月", self.now), "2026-11")
        self.assertEqual(core.month_scope("2026-1", self.now), "2026-01")
        self.assertEqual(core.month_scope("2027-02", self.now), "2027-02")
        # 年份交界。
        january = datetime(2027, 1, 3, tzinfo=timezone.utc)
        self.assertEqual(core.month_scope("last", january), "2026-12")
        with self.assertRaises(ValueError):
            core.month_scope("2026-13", january)
        with self.assertRaises(ValueError):
            core.month_scope("昨天", january)

    def test_parse_bad_stamp_counts_as_long_ago(self):
        self.assertLess(core.remaining("garbage", self.now).total_seconds(), 0)


def article(group, n, **fields):
    base = {
        "id": core.Board.key(group, n),
        "n": n,
        "group": group,
        "status": core.OPEN,
        "author": "10001",
        "author_name": "甲",
        "reviewer": "",
        "reviewer_name": "",
        "via": "",
        "time": "2026-12-10T10:00:00+08:00",
        "message_id": f"m{n}",
    }
    return {**base, **fields}


class BoardTests(unittest.TestCase):
    def test_roundtrip_and_lookup(self):
        board = core.Board()
        self.assertEqual(board.next_number("g"), 1)
        self.assertEqual(board.next_number("g"), 2)
        board.add(article("g", 1, status=core.DONE))
        board.add(article("g", 2))
        board.add(article("other", 1))
        restored = core.Board(board.dump())
        self.assertEqual([a["n"] for a in restored.of("g")], [1, 2])
        self.assertEqual([a["n"] for a in restored.open("g")], [2])
        self.assertEqual([a["n"] for a in restored.open_all()], [2, 1])
        self.assertEqual(restored.get(core.Board.key("g", 2))["status"], core.OPEN)
        self.assertEqual(restored.find_by_message("m2")["n"], 2)
        self.assertIsNone(restored.find_by_message(""))
        restored.remove(core.Board.key("g", 2))
        self.assertEqual(len(restored.of("g")), 1)
        self.assertEqual(restored.next_number("g"), 3)

    def test_forced_order_rotates_and_skips_author(self):
        board = core.Board()
        order = ["10001", "10002", "10003"]
        self.assertEqual(board.pick_forced("g", order, "10001"), "10002")
        self.assertEqual(board.pick_forced("g", order, "10001"), "10003")
        self.assertEqual(board.pick_forced("g", order, "10001"), "10002")
        self.assertEqual(board.pick_forced("g", order, "10002"), "10003")
        # 每个群的轮转互不影响；顺序变短后游标按新长度取模。
        self.assertEqual(board.pick_forced("g", ["10001", "10002"], "10003"), "10001")
        self.assertEqual(board.pick_forced("g", ["10001", "10002"], "10001"), "10002")
        self.assertEqual(board.pick_forced("h", order, "10009"), "10001")
        self.assertEqual(board.pick_forced("g", [], "10009"), "")
        self.assertEqual(board.pick_forced("g", ["10001"], "10001"), "")
        self.assertEqual(core.Board(board.dump()).cursor, board.cursor)

    def test_stats_split_by_month_and_by_how_the_reviewer_got_it(self):
        board = core.Board()
        board.add(article("g", 1, status=core.DONE, reviewer="10002", reviewer_name="乙", via=core.VIA_CLAIM))
        board.add(article("g", 2, reviewer="10002", reviewer_name="乙", via=core.VIA_ASSIGN, status=core.ASSIGNED))
        board.add(article("g", 3, time="2026-11-02T10:00:00+08:00", reviewer="10003", via=core.VIA_ASSIGN, status=core.ASSIGNED))
        board.add(article("g", 4))
        board.add(article("other", 1, author="10009"))

        rows = board.stats("g")
        self.assertEqual(rows["10001"], {"name": "甲", "authored": 4, "claimed": 0, "assigned": 0, "done": 0})
        self.assertEqual(rows["10002"], {"name": "乙", "authored": 0, "claimed": 1, "assigned": 1, "done": 1})
        self.assertEqual(rows["10003"]["assigned"], 1)
        self.assertNotIn("10009", rows)

        november = board.stats("g", "2026-11")
        self.assertEqual(november["10001"]["authored"], 1)
        self.assertEqual(november["10003"]["assigned"], 1)
        self.assertNotIn("10002", november)

    def test_used_files(self):
        board = core.Board()
        board.add(article("g", 1, file_message_id="f9"))
        self.assertEqual(board.used_files(), {"f9"})

    def test_v1_state_migrates_articles_seq_and_cursor_to_adapter_scope(self):
        legacy = article("10001", 2, adapter="main")
        board = core.Board(
            {
                "v": 1,
                "articles": {legacy["id"]: legacy},
                "seq": {"10001": 5},
                "cursor": {"10001": 1},
            }
        )
        migrated = board.of("main:10001")[0]
        self.assertEqual(migrated["scope"], "main:10001")
        self.assertEqual(migrated["id"], core.Board.key("main:10001", 2))
        self.assertEqual(board.next_number("main:10001"), 6)
        self.assertEqual(board.pick_forced("main:10001", ["10002"], "10001"), "10002")
        self.assertEqual(board.cursor["main:10001"], 0)

    def test_handled_actions_roundtrip_and_are_bounded(self):
        board = core.Board()
        self.assertFalse(board.is_handled(""))
        self.assertTrue(board.mark_handled("claim-once"))
        self.assertFalse(board.mark_handled("claim-once"))
        self.assertTrue(core.Board(board.dump()).is_handled("claim-once"))

        for index in range(core.HANDLED_LIMIT + 1):
            board.mark_handled(f"message-{index}")
        self.assertEqual(len(board.handled), core.HANDLED_LIMIT)
        self.assertFalse(board.is_handled("claim-once"))

    def test_handled_buckets_are_isolated_windowed_and_snapshot_restorable(self):
        board = core.Board()
        board.mark_handled("submit:main:g:s0", 1000.0)
        for index in range(core.HANDLED_LIMIT + 5):
            board.mark_handled(f"claim:main:g:c{index}", 1000.0 + index)
        self.assertTrue(board.is_handled("submit:main:g:s0", now_ts=1200.0))
        # 超出重放时间窗后，同 ID 复用不再判重，且重新记录会刷新时间戳。
        self.assertFalse(board.is_handled("submit:main:g:s0", now_ts=1000.0 + core.REPLAY_WINDOW_SECONDS + 1))
        self.assertTrue(board.mark_handled("submit:main:g:s0", 2000.0))
        self.assertTrue(board.is_handled("submit:main:g:s0", now_ts=2100.0))

        snap = board.snapshot()
        board.mark_handled("claim:main:g:temp", 2000.0)
        board.restore(snap)
        self.assertFalse(board.is_handled("claim:main:g:temp", now_ts=2000.0))

        restored = core.Board(board.dump_state(), board.dump_handled())
        self.assertTrue(restored.is_handled("submit:main:g:s0", now_ts=2100.0))
        self.assertFalse(restored.is_handled("submit:main:g:s0", now_ts=2000.0 + core.REPLAY_WINDOW_SECONDS + 1))

        self.assertTrue(core.within_replay_window("2026-12-10T10:00:00+08:00", core.parse("2026-12-10T10:05:00+08:00").timestamp()))
        self.assertFalse(core.within_replay_window("2026-12-10T10:00:00+08:00", core.parse("2026-12-10T10:15:00+08:00").timestamp()))

    def test_find_by_quote_peek_forced_and_mixed_article_numbers(self):
        board = core.Board()
        art = article("g", 1, announce_message_id="ann1", file_message_id="f1")
        bad = article("g", "bad", message_id="m_bad")
        board.add(art)
        board.add(bad)
        self.assertIs(board.find_by_quote("m1", scope="g"), art)
        self.assertIs(board.find_by_quote("ann1", scope="g"), art)
        self.assertIs(board.find_by_quote("f1", scope="g"), art)
        self.assertEqual(len(board.of("g")), 2)

        qq, next_cursor = board.peek_forced("g", ["10001", "10002"], "10001")
        self.assertEqual((qq, next_cursor), ("10002", 0))
        self.assertNotIn("g", board.cursor)

    def test_message_and_file_lookups_are_scoped_by_adapter(self):
        board = core.Board()
        main_scope = core.scope_key("main", "g")
        other_scope = core.scope_key("other", "g")
        main_article = article(
            "g", 1, adapter="main", scope=main_scope, message_id="same", file_message_id="f1"
        )
        other_article = article(
            "g", 2, adapter="other", scope=other_scope, message_id="same", file_message_id="f2"
        )
        board.add(main_article)
        board.add(other_article)
        self.assertIs(board.find_by_message("same", scope=main_scope), main_article)
        self.assertIs(board.find_by_message("same", scope=other_scope), other_article)
        self.assertEqual(board.used_files(main_scope), {"f1"})
        self.assertEqual(board.used_files(other_scope), {"f2"})


if __name__ == "__main__":
    unittest.main()
