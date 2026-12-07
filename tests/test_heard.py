import unittest

from landline_agent.voice.gemini_live import HEARD_UNHEARD_MAX, heard_hint, split_heard


class SplitHeard(unittest.TestCase):
    def test_split_at_the_played_share_of_the_audio(self):
        # 10 characters, 4 s of audio, 2 s played -> the first half was heard
        self.assertEqual(split_heard("好喔十二點半可以嗎", 2.0, 4.0)[0], "好喔十二")
        self.assertEqual(split_heard("一二三四五六七八九十", 1.0, 4.0), ("一二", "三四五六七八九十"))   # 2.5 characters played: the third is cut

    def test_nothing_played_or_all_played(self):
        self.assertEqual(split_heard("你好", 0.0, 2.0), ("", "你好"))
        self.assertEqual(split_heard("你好", 5.0, 2.0), ("你好", ""))
        self.assertEqual(split_heard("你好", -1.0, 2.0), ("", "你好"))

    def test_no_audio_means_nothing_heard(self):
        self.assertEqual(split_heard("你好", 1.0, 0.0), ("", "你好"))


class HeardHint(unittest.TestCase):
    def test_short_miss_is_not_worth_a_note(self):
        self.assertIsNone(heard_hint("好喔，十二點半可以", "。好"))
        self.assertIsNone(heard_hint("好", ""))

    def test_quotes_where_it_stopped_and_what_was_missed(self):
        h = heard_hint("好喔，十二點半可以。", "另外想請問可以準備兒童椅嗎？")
        self.assertIn("「好喔，十二點半可以。」就被對方打斷", h)
        self.assertIn("「另外想請問可以準備兒童椅嗎？」", h)

    def test_cut_before_any_word(self):
        self.assertIn("你剛開口就被對方打斷", heard_hint("", "你好，我想訂位"))

    def test_long_miss_is_shortened(self):
        h = heard_hint("對", "字" * 200)
        self.assertIn("字" * HEARD_UNHEARD_MAX + "……", h)
        self.assertNotIn("字" * (HEARD_UNHEARD_MAX + 1), h)


if __name__ == "__main__":
    unittest.main()
