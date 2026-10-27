import unittest

from landline_agent.voice.line_audio import BASE_GAIN, MAX_GAIN, AutoGain, is_hold_phrase


class Gain(unittest.TestCase):
    """10-27: a transferred callee 20 dB quieter than the operator was turned into silence."""

    def test_quiet_voice_is_lifted(self):
        g = AutoGain()
        for _ in range(200):
            g.update(60)                       # raw level of the quiet person on 10-27
        self.assertGreater(g.gain * 60, 1500)  # well above the old 700 floor
        self.assertLessEqual(g.gain, MAX_GAIN)

    def test_normal_voice_keeps_the_old_gain(self):
        g = AutoGain()
        for _ in range(200):
            g.update(1500)
        self.assertEqual(g.gain, BASE_GAIN)

    def test_a_loud_voice_after_a_quiet_one_drops_the_gain_quickly(self):
        g = AutoGain()
        for _ in range(200):
            g.update(60)
        for _ in range(10):                    # 0.2 s of a loud voice
            g.update(1500)
        self.assertLess(g.gain, 6)

    def test_no_voice_yet_means_base_gain(self):
        self.assertEqual(AutoGain().gain, BASE_GAIN)


class Hold(unittest.TestCase):
    def test_hold_and_menu_phrases(self):
        for t in ("請稍後", "请稍后。", "该分机忙线中。呼叫总机请按 0", "订位是 5566，我帮你转",
                  "請直撥分機號碼", "For bookings, press 2.", "please hold"):
            with self.subTest(t=t):
                self.assertTrue(is_hold_phrase(t))

    def test_a_person_answering_is_not_hold(self):
        for t in ("月光小館外場你好", "喂", "王先生", "大概是350元", "你可以打分機5566找他"):
            with self.subTest(t=t):
                self.assertFalse(is_hold_phrase(t))


class WaitStep(unittest.TestCase):
    """The 10-27 call, transcript by transcript."""

    def step(self, text, waiting, recall=False, opened=True, answered=True):
        from landline_agent.voice.gemini_live import wait_step, word_chars
        return wait_step(text, word_chars(text), waiting=waiting, recall=recall, opened=opened, answered=answered)

    def test_the_transfer_call(self):
        self.assertEqual(self.step("For bookings, press 2.", True), "hold")
        self.assertEqual(self.step("请稍后。", True), "hold")
        self.assertEqual(self.step("该分机忙线中。呼叫总机请按 0。", True), "hold")
        self.assertEqual(self.step("月光小館櫃台林小姐你好", True), "unmute")
        self.assertEqual(self.step("訂位是 5566 王先生，我幫你轉", False), "start")
        self.assertEqual(self.step("月光小館外場你好", True), "unmute")

    def test_a_normal_answer_does_nothing(self):
        self.assertIsNone(self.step("大概是350元", False))

    def test_noise_without_words_keeps_waiting(self):
        self.assertIsNone(self.step("<noise>", True))

    def test_while_recalled_only_the_hub_unmutes(self):
        self.assertIsNone(self.step("喂你好", True, recall=True))


if __name__ == "__main__":
    unittest.main()
