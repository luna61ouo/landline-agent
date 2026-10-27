"""What the callee side of the line sounds like: loudness, hold, menus.

Learned on a real call that went switchboard -> menu -> transfer:
  - After the transfer the person spoke about 20 dB quieter than the operator.
    A fixed gain plus an absolute loudness floor turned his whole answer into
    silence before it reached the model, so the assistant asked the same
    question three times.  AutoGain lifts quiet callees; the floor for "is
    this voice" moves to the raw line level, relative to the background.
  - "請稍後", "該分機忙線中", "我幫你轉" unmuted a waiting assistant, which then
    said "好，謝謝" to a recording and talked into the transfer ringback.
    Waiting now ends only on words that are not a hold or menu phrase.
  - The pre-generated greeting played over the switchboard's recorded menu;
    the fix for that lives in the engine (listen first, then answer).

Everything here is pure: the engine feeds levels and transcripts in.
"""
from __future__ import annotations

import re

BASE_GAIN = 4.0         # analog lines are quiet; never less than this
MAX_GAIN = 32.0         # a very quiet transferred call needed about 30x
TARGET_RMS = 3000.0     # where the callee's voice should land after gain
RAW_VOICE_FLOOR = 40    # raw (un-amplified) level below which nothing counts as voice


class AutoGain:
    """Follows the callee's voice level (only frames already judged as voice)
    and picks a gain that brings it to TARGET_RMS, between BASE_GAIN and MAX_GAIN.
    Rises slowly, falls fast: a sudden loud voice must not be blasted."""

    def __init__(self, base: float = BASE_GAIN, max_gain: float = MAX_GAIN, target: float = TARGET_RMS):
        self.base, self.max_gain, self.target = base, max_gain, target
        self.level = 0.0

    def update(self, raw_rms: float) -> None:
        if self.level == 0.0:
            self.level = raw_rms
        elif raw_rms > self.level:
            self.level += (raw_rms - self.level) * 0.3
        else:
            self.level += (raw_rms - self.level) * 0.05

    @property
    def gain(self) -> float:
        if self.level <= 0:
            return self.base
        return max(self.base, min(self.max_gain, self.target / self.level))


# Simplified forms too: the recogniser often writes 请稍后 / 该分机忙线中.
_HOLD = re.compile(
    r"請稍[後候等]|请稍[后候等]|稍等一下|請等一下|请等一下|"
    r"幫[你您]轉|帮[你您]转|為您轉|为您转|轉接中|转接中|正在轉接|正在转接|"
    r"忙線|忙线|請直撥|请直拨|請按|请按|請輸入|请输入|輸入分機|输入分机|請勿掛斷|请勿挂断|"
    r"please hold|press \d|extension",
    re.IGNORECASE)


def is_hold_phrase(text: str) -> bool:
    """A hold prompt, a menu or "I'll transfer you": the assistant should keep quiet."""
    return bool(_HOLD.search(text or ""))
