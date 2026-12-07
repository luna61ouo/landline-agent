"""Voice engine on Gemini Live: one phone call, audio in and out in real time.

Behaviour carried over from the original system, each item learned on real calls:
  - The callee answers before we speak: on analog lines the hub's answer
    detection opens the gate; until then nothing goes to the model.
  - The assistant listens first and answers what the callee actually said
    (10-27: chosen over speed).  The old pre-greeting - generated
    while ringing, played at pick-up - talked over menus and greetings it had
    not heard; it is still available with pregreet=True but off by default.
  - Silence kick: nobody spoke for a while after pick-up -> the assistant opens.
  - Waiting for a human (transfer / hold music) mutes the assistant until the
    callee speaks for 0.3 s; prompts alone could not stop it talking to silence.
  - Optional nudge when the assistant goes quiet after a question.
  - Quiet callee: the line stays silent after the assistant finished -> it is
    told to say goodbye and hang up; still nothing a while later -> the system
    hangs up.  (Without this a silent callee kept the call open until max_sec.)
  - Interruptions drop the queued speech at once.
"""
from __future__ import annotations

import asyncio
import os

from google import genai
from google.genai import types

from ..audio import audioop
from .noise_gate import NoiseGate
from .line_audio import RAW_VOICE_FLOOR, AutoGain, is_hold_phrase
from ..domain.prompt import HANGUP_HINT  # noqa: F401  (re-exported for callers that build prompts)

IN_GAIN = 4.0               # analog lines are quiet
CALLEE_VOICE_RMS = 700
SILENCE_KICK = 2.0
END_SILENCE_MS = 800
START_SENS = types.StartSensitivity.START_SENSITIVITY_LOW   # 11-13 replay: HIGH did not stop the talk-over either
BARGE_RAW_RMS = 400         # callee this loud (raw line level) while we talk = they are talking over us;
                            # our own echo on the analog line stays far below (11-13 call: < 50)
BARGE_MS = 300              # ...for this long -> stop our audio and drop the rest of that answer
HANGUP_GRACE = 1.2          # after our goodbye, keep the line open this long for theirs
HANGUP_GRACE_MAX = 4.0      # ...and at most this long while they are still talking        # the callee's turn is over only after this much quiet
VOICE_NUDGE_AFTER = 2.5     # callee made a sound, no words came through, line quiet this long -> nudge
VOICE_NUDGE_MIN_MS = 250    # ...and the sound lasted at least this long (not a click)
RING_LIMIT = 50             # still ringing after this long = nobody answers
CWC_TRIGGER, CWC_TARGET = 10000, 6000   # sliding context window: long calls stay affordable

# After an interruption, tell the model how far the callee actually heard (11-30, idea from
# ADK's cascade mode).  The model generates faster than the line plays, so when the callee
# cuts in it believes it said seconds more than they heard, and then carries on with its
# own list or assumes things were already said.
#   "client"   = send_client_content(turn_complete=False): context only, no reply triggered
#   "realtime" = send_realtime_input(text=...)
#   ""         = off
HEARD_HINT_MODE = os.environ.get("LANDLINE_HEARD_HINT", "client")
HEARD_HINT_MIN_CHARS = 3    # less unheard than this is not worth a note ("子，六位" = 3 must count)
HEARD_TAIL_CHARS = 24       # how much of the heard part to quote
HEARD_UNHEARD_MAX = 80      # quote at most this much of the unheard part

# Texts sent to the model (Taiwanese Mandarin, like the hard rules).
NUDGE_TEXT = "（對方剛剛問了你問題、正在等你回答。現在就回答；資料裡沒有的就說不知道。）"
# 11-13: the clerk's short "對對，沒錯" after the final recap never came through as words,
# the assistant stayed silent ten seconds and the clerk hung up without a thank-you.
VOICE_NUDGE_TEXT = ("（對方剛剛有出聲回應，但太短你可能沒聽清楚。如果你剛剛是在做最後的複述確認，"
                    "就當作他說對了：現在說「好，謝謝您，麻煩了，掰掰」，然後呼叫 end_call。"
                    "如果不是最後確認，就簡短請他再說一次。）")
PREGREET_TAIL = "（這段開場白會在對方接起來的瞬間播放，所以要一口氣講完：打招呼、說明來意、接著問第一個問題，中間不要停下來等對方。）"
QUIET_TEXT = "（對方已經好一陣子沒有出聲。請用一句話禮貌道別，然後呼叫 end_call 掛斷。）"
QUIET_GRACE = 10.0          # after the goodbye prompt, the system hangs up if the call is still open
QUIET_AFTER_TALK = 30.0     # once the callee has spoken, a pause may be "let me check" - wait much longer
KICK_TEXT = ("（電話已接通。如果剛剛是真人在講話、或一直沒人講話，現在由你打招呼、說明來意；"
             "如果聽到的是語音選單或錄音，繼續保持安靜。）")
RECALL_TEXT = ("（系統更正：剛才其實還在響鈴，對方沒有接起來，也沒聽到你說的話。"
               "現在保持安靜，不要說話，等系統通知對方接起來。）")
REANSWER_TEXT = ("（對方現在真的接起來了。剛才的話對方沒聽到：如果對方先開口就回應他，"
                 "否則現在簡短打招呼、說明來意、問第一個問題。）")

HUMAN_BACK_TEXT = ("（真人接起來了。你在等待時說的話對方都沒聽到。現在回應這個人："
                   "如果他還不知道你是誰，簡短說明你代表誰、來意，再問問題。）")
WAIT_TIMEOUT = 60.0         # waiting this long with no words from a person: ask the model to check the line
WAIT_TIMEOUT_TEXT = ("（已經等了一分鐘還沒有真人說話。說一句「請問有人在嗎？」，然後停下來等對方回應，"
                     "先不要掛斷。之後還是完全沒人回應，系統會再提醒你。）")

# Don't talk over the callee's "hello" (on a real call the callee answered with the
# business name and the pre-greeting started in the same instant, both talked at once).
GREET_AFTER_QUIET = 0.6     # the callee's opening words are over after this much quiet
GREET_WAIT_INFERRED = 1.5   # pick-up only inferred: give them this long to say hello first
GREET_WAIT_MAX = 5.0        # background noise must not keep the greeting waiting forever
INFERRED = ("ringback_stopped", "no_tone", "ring_cut")


def greet_ready(now: float, t_ans: float, last_voiced: float, heard: bool, inferred: bool) -> bool:
    """Pure decision: may the pre-greeting start now?  heard = the callee has said something
    since pick-up (or was talking when the gate opened)."""
    if now - t_ans >= GREET_WAIT_MAX:
        return True
    if heard:
        return now - last_voiced >= GREET_AFTER_QUIET
    return now - t_ans >= (GREET_WAIT_INFERRED if inferred else 0.0)


MIN_HEARD_CHARS = 2        # recognised characters before we believe the callee said something


def wait_step(text: str, n_chars: int, *, waiting: bool, recall: bool, opened: bool, answered: bool) -> str | None:
    """Pure decision on one piece of the callee's transcript (10-27 transfer call):
    "hold" = still on hold, stay muted; "unmute" = a person spoke; "start" = a hold
    or menu phrase arrived while talking -> mute and wait; None = nothing to do."""
    hold = is_hold_phrase(text)
    if waiting and not recall:
        if hold:
            return "hold"
        if n_chars >= MIN_HEARD_CHARS and opened:
            return "unmute"
        return None
    if not waiting and hold and opened and answered:
        return "start"
    return None


KEYS_PER_PRESS = 16         # one menu choice or one extension number, not a phone number
KEYS_PER_CALL = 48


def press_check(raw: str, answered: bool, pressed: int) -> tuple[str, str | None]:
    """Which keys the model may press now.  Returns (digits, error).

    Keys only go out after the callee answered: while the call is still being
    connected, extra digits could be taken by the exchange as more of the number
    being dialled (2026-12-07 audit)."""
    digits = "".join(c for c in str(raw) if c in "0123456789*#wW")
    n = sum(c not in "wW" for c in digits)
    if not answered:
        return "", "the call is not answered yet; keys can only be pressed after it is"
    if n == 0:
        return "", "no keys given"
    if n > KEYS_PER_PRESS:
        return "", f"at most {KEYS_PER_PRESS} keys at a time"
    if pressed + n > KEYS_PER_CALL:
        return "", f"at most {KEYS_PER_CALL} keys per call"
    return digits, None


def word_chars(text: str) -> int:
    """Characters that look like words (CJK or letters); tags like <noise> do not count."""
    import re
    text = re.sub(r"<[^>]*>|\{[^}]*\}|\[[^\]]*\]", "", text)
    return sum(1 for c in text if c.isalpha())


def split_heard(text: str, heard_sec: float, total_sec: float) -> tuple[str, str]:
    """Pure: split one answer's transcript at the share of its audio that was played.

    The transcript comes as whole sentences ahead of the audio (11-30 replay: the full
    "不好意思，您是說兩點半嗎？" arrived with the first audio chunk), so when a piece
    arrived says nothing about when it was heard; the share of the audio does."""
    if total_sec <= 0:
        return "", text
    k = int(len(text) * min(1.0, max(0.0, heard_sec / total_sec)))   # a half-played character was not heard
    return text[:k], text[k:]


def heard_hint(heard: str, unheard: str) -> str | None:
    """The note for the model, or None when too little went unheard to matter."""
    if word_chars(unheard) < HEARD_HINT_MIN_CHARS:
        return None
    tail, miss = heard.strip()[-HEARD_TAIL_CHARS:], unheard.strip()
    if len(miss) > HEARD_UNHEARD_MAX:
        miss = miss[:HEARD_UNHEARD_MAX] + "……"
    said = f"你剛剛講到「{tail}」就被對方打斷" if word_chars(tail) else "你剛開口就被對方打斷"
    return (f"（系統提示：{said}，後面這段對方沒有聽到：「{miss}」。現在先聽完、回應對方說的話；"
            "沒聽到的內容如果還需要，之後找空檔用一句話簡短補上，不要整段重講。）")


def quiet_step(now: float, ai_last: float, last_voiced: float, prompted_at: float,
               quiet_after: float | None, *, answered: bool, speaking: bool, waiting: bool,
               callee_spoke: bool = False) -> str | None:
    """Pure decision for a silent line: None, "prompt" (ask for a goodbye) or "hangup".

    Counts from whichever was later: the end of the assistant's speech or the
    callee's last voiced audio.  quiet_after applies to a callee who never said
    a word; once they have spoken, the limit is at least QUIET_AFTER_TALK.  Never fires while the assistant is talking,
    before pick-up, or while waiting for a human on hold."""
    if not quiet_after or not answered or speaking or waiting or ai_last == 0.0:
        return None
    if prompted_at:
        if last_voiced > prompted_at:
            return None      # the callee spoke after the prompt; the conversation goes on
        return "hangup" if now - max(prompted_at, ai_last) > QUIET_GRACE else None
    limit = max(quiet_after, QUIET_AFTER_TALK) if callee_spoke else quiet_after
    return "prompt" if now - max(ai_last, last_voiced) > limit else None


def _decl(tool: dict) -> types.FunctionDeclaration:
    params = tool.get("parameters")
    return types.FunctionDeclaration(name=tool["name"], description=tool["description"],
                                     parameters=types.Schema(**_schema(params)) if params else None)


def _schema(d: dict) -> dict:
    out = {"type": d["type"]}
    if "properties" in d:
        out["properties"] = {k: types.Schema(**_schema(v)) for k, v in d["properties"].items()}
    if "required" in d:
        out["required"] = d["required"]
    return out


def _usage(um) -> dict:
    d = {"in": um.prompt_token_count or 0, "out": um.response_token_count or 0}
    for k, details in (("in", um.prompt_tokens_details), ("out", um.response_tokens_details)):
        for m in details or []:
            d[f"{k}_{str(m.modality).split('.')[-1].lower()}"] = m.token_count
    return d


class GeminiLive:
    def __init__(self, api_key: str, model: str, voice: str | None = None):
        self.api_key, self.model, self.voice = api_key, model, voice

    def _config(self, instructions: str, tools) -> types.LiveConnectConfig:
        speech = None
        if self.voice:
            speech = types.SpeechConfig(voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice)))
        return types.LiveConnectConfig(
            response_modalities=["AUDIO"], system_instruction=instructions, speech_config=speech,
            context_window_compression=types.ContextWindowCompressionConfig(
                trigger_tokens=CWC_TRIGGER, sliding_window=types.SlidingWindow(target_tokens=CWC_TARGET)),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            tools=[types.Tool(function_declarations=[_decl(t) for t in tools])],
            # background noise must not count as the callee starting to talk
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=START_SENS,
                    # 11-13: shop staff pause mid-sentence ("一點是嗎？……我們兩點半休息"); the default
                    # end-of-turn cut in at the breath and the assistant talked over them
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                    silence_duration_ms=END_SILENCE_MS)),
        )

    async def run(self, line, instructions: str, log, tools, max_sec: int = 300, nudge_after: float | None = None,
                  inject: asyncio.Queue | None = None, silence_kick: float = SILENCE_KICK,
                  quiet_after: float | None = None,
                  pregreet: bool = False, tool_handlers: dict | None = None) -> tuple[str, str]:
        """Run one connected call.  Returns (end reason, who ended it).

        inject / tool_handlers are only for operator-authorized plugins; the
        request API cannot reach them."""
        log.prompt("assistant", instructions)
        st = {"rs_in": None, "rs_out": None, "voiced_ms": 0, "last_voiced": 0.0, "heard_at": 0.0, "heard_chars": 0, "nudge_chars": 0, "callee_turn": False, "waiting": False,
              "wait_voiced": 0, "ai_last": 0.0, "nudged_for": 0.0, "t0": 0.0, "held": [] if pregreet else None,
              "opened": False, "quiet_at": 0.0, "wait_since": 0.0, "recall": False,
              "post_ai_ms": 0, "vnudged_for": -1.0, "barge_ms": 0, "drop_turn": False, "post_ai_first": 0.0,
              "turns": {}, "turn_no": 0, "gen": False, "cut": None}
        gate = NoiseGate(min_rms=CALLEE_VOICE_RMS)        # while the assistant talks: strict, its own echo is on the line
        raw_gate = NoiseGate(min_rms=RAW_VOICE_FLOOR)     # otherwise: relative to the background, so quiet callees count
        agc = AutoGain(base=IN_GAIN)

        def ai_head():
            return log.now() + line.queued_sec()

        def start_waiting(why: str):
            st["waiting"], st["wait_voiced"], st["wait_since"] = True, 0, log.now()
            line.clear()
            st["turns"], st["cut"] = {}, None      # waiting has its own note for the model
            log.note("ai", f"waiting for a human (muted, {why})")
            log.event("wait_start", why=why)

        async def human_back(text: str):
            st["waiting"] = False
            log.event("wait_end", heard=text[:40])
            log.note("ai", "a person spoke, unmuted")
            await session.send_realtime_input(text=HUMAN_BACK_TEXT)

        def turn_rec(n: int) -> dict:
            # one answer: its transcript, seconds of audio generated (dropped ones too),
            # when its playback started and ended, seconds that went onto the line
            return st["turns"].setdefault(n, {"text": "", "audio": 0.0, "start": 0.0, "end": 0.0, "queued": 0.0})

        def mark_cut():
            """The callee cut in now: remember which answer was playing and how much of it went out."""
            if st["cut"]:
                return
            now = log.now()
            for n in sorted(st["turns"]):
                r = st["turns"][n]
                if r["start"] and r["end"] > now:
                    st["cut"] = (n, min(now - r["start"], r["queued"]))
                    return

        async def resolve_cut():
            """The assistant was cut off: tell the model what the callee did not hear.
            Runs once the cut turn has finished generating, so the unheard rest is known."""
            cut, st["cut"] = st["cut"], None
            if not cut or st["waiting"] or st["recall"]:
                return
            n, heard_sec = cut
            r = turn_rec(n)
            heard, unheard = split_heard(r["text"], heard_sec, r["audio"])
            unheard += "".join(st["turns"][k]["text"] for k in sorted(st["turns"]) if k > n)
            st["turns"] = {}                    # never report the same words twice
            hint = heard_hint(heard, unheard) if HEARD_HINT_MODE else None
            log.event("heard_split", heard=heard[-40:], unheard=unheard[:80], sent=bool(hint), mode=HEARD_HINT_MODE)
            if not hint:
                return
            log.note("system", hint)
            try:
                if HEARD_HINT_MODE == "client":
                    await session.send_client_content(
                        turns=types.Content(role="user", parts=[types.Part(text=hint)]), turn_complete=False)
                else:
                    await session.send_realtime_input(text=hint)
            except Exception as e:      # a model that refuses mid-call content must not end the call
                log.event("error", where="heard_hint", error=repr(e))

        async with genai.Client(api_key=self.api_key).aio.live.connect(
                model=self.model, config=self._config(instructions, tools)) as session:
            log.event("model_connected")

            async def kickoff():
                if pregreet:
                    log.event("kickoff", reason="pregreet")
                    await session.send_realtime_input(text=KICK_TEXT + PREGREET_TAIL)
                    return
                await line.answered.wait()
                st["t0"] = log.now()
                while st["ai_last"] == 0.0:
                    await asyncio.sleep(0.2)
                    now = log.now()
                    spoke = st["voiced_ms"] >= 200 and now - st["last_voiced"] > 0.8
                    # never just because the callee is quiet at pick-up: give them silence_kick
                    # seconds to say hello, and answer what they said (10-27)
                    if spoke or (now - st["t0"] > silence_kick and now - st["last_voiced"] > 0.8):
                        log.event("kickoff", reason="callee_spoke" if spoke else f"silence_{silence_kick:g}s")
                        await session.send_realtime_input(text=KICK_TEXT)
                        return

            async def opener():
                """When the callee picks up, play the pre-generated greeting."""
                await line.answered.wait()
                log.note("system", f"callee answered ({line.answer_how})")
                if pregreet:
                    t_ans, heard = log.now(), bool(line.callee_talking)
                    while True:
                        now = log.now()
                        heard = heard or st["last_voiced"] > t_ans
                        # the "answered" event arrives a moment before the callee's audio: count
                        # a callee who was talking at pick-up as voiced at least until then
                        last = max(st["last_voiced"], t_ans) if heard else st["last_voiced"]
                        if greet_ready(now, t_ans, last, heard, line.answer_how in INFERRED):
                            break
                        await asyncio.sleep(0.05)
                    log.event("greet_wait", sec=round(log.now() - t_ans, 2), heard=heard, how=line.answer_how)
                st["opened"] = True
                if pregreet:
                    held, st["held"] = st["held"], None
                    log.event("pregreet_play", sec=round(sum(len(c) for c in held) / 16000, 2))
                    for pcm8 in held:
                        log.audio("ai", audioop.ratecv(pcm8, 2, 1, 8000, 16000, None)[0], at=ai_head())
                        line.play(pcm8)
                        st["ai_last"] = ai_head()
                        st["post_ai_ms"] = 0

            async def watchdog():
                while True:
                    await asyncio.sleep(0.2)
                    now = log.now()
                    if now > max_sec:
                        return "max_duration", "system"
                    if st["waiting"] and not st["recall"] and st["wait_since"] and now - st["wait_since"] > WAIT_TIMEOUT:
                        st["waiting"] = False
                        log.event("wait_timeout")
                        log.note("system", f"no person after {WAIT_TIMEOUT:g} s of waiting")
                        await session.send_realtime_input(text=WAIT_TIMEOUT_TEXT)
                    if not line.answered.is_set() and now > RING_LIMIT:
                        log.note("system", f"no answer after {RING_LIMIT} s")
                        return "no_answer", "system"
                    # nudge and the silence logic go by what the recogniser heard as words, not by
                    # loudness: background voices and music are loud but rarely come out as words
                    if (nudge_after and not st["waiting"] and line.queued_sec() == 0
                            and not st["callee_turn"] and st["heard_chars"] > st["nudge_chars"]
                            and st["heard_at"] > st["ai_last"] and st["heard_at"] != st["nudged_for"]
                            and now - st["heard_at"] > nudge_after):
                        st["nudged_for"], st["nudge_chars"] = st["heard_at"], st["heard_chars"]
                        log.event("nudge", silent_sec=round(now - st["heard_at"], 1))
                        await session.send_realtime_input(text=NUDGE_TEXT)
                    if (not st["waiting"] and line.queued_sec() == 0 and not st["callee_turn"]
                            and st["ai_last"] > 0 and st["vnudged_for"] != st["ai_last"]
                            and st["post_ai_ms"] >= VOICE_NUDGE_MIN_MS
                            and st["heard_at"] <= st["ai_last"]
                            and now - st["post_ai_first"] > VOICE_NUDGE_AFTER + 0.5):
                        # 11-13 replay: the restaurant's background kept the line "loud" for ten
                        # seconds after the clerk's "對對", so waiting for quiet never fired.
                        # Count from when the callee started answering instead.
                        st["vnudged_for"] = st["ai_last"]
                        log.event("voice_nudge", voiced_ms=st["post_ai_ms"], since_sec=round(now - st["post_ai_first"], 1))
                        await session.send_realtime_input(text=VOICE_NUDGE_TEXT)
                    q = quiet_step(now, st["ai_last"], st["heard_at"], st["quiet_at"], quiet_after,
                                   answered=line.answered.is_set(), speaking=line.queued_sec() > 0 or st["callee_turn"],
                                   waiting=st["waiting"], callee_spoke=st["heard_chars"] >= MIN_HEARD_CHARS)
                    if q == "prompt":
                        st["quiet_at"] = now
                        log.event("quiet_prompt", silent_sec=round(now - max(st["ai_last"], st["heard_at"]), 1))
                        await session.send_realtime_input(text=QUIET_TEXT)
                    elif q == "hangup":
                        log.note("system", "callee stayed silent, hanging up")
                        return "callee_silent", "system"
                    elif st["quiet_at"] and st["heard_at"] > st["quiet_at"]:
                        st["quiet_at"] = 0.0

            async def recaller():
                """10-24: the hub opened on an inference and the ring came back.  Stop talking
                into the ringback, mute until the real pick-up, then start over."""
                recalled = getattr(line, "recalled", None)
                if recalled is None:
                    return
                while True:
                    await recalled.wait()
                    recalled.clear()
                    log.event("recalled", dropped_sec=round(line.queued_sec(), 2))
                    log.note("system", "still ringing - the pick-up was misjudged; assistant muted")
                    line.clear()
                    st["turns"], st["cut"] = {}, None
                    st["waiting"], st["wait_voiced"], st["recall"] = True, -10**9, True   # only the real pick-up unmutes
                    await session.send_realtime_input(text=RECALL_TEXT)
                    await line.answered.wait()
                    if line.ended.is_set():
                        return
                    st["waiting"], st["recall"], st["heard_at"], st["ai_last"] = False, False, log.now(), log.now()
                    log.event("reanswered", how=line.answer_how)
                    log.note("system", f"callee answered ({line.answer_how})")
                    await session.send_realtime_input(text=REANSWER_TEXT)

            async def injector():
                while True:
                    text = await inject.get()
                    log.note("system", text)
                    await session.send_realtime_input(text=text)

            async def uplink():
                while not line.ended.is_set():
                    try:
                        raw = await asyncio.wait_for(line.audio_in.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    raw_rms = audioop.rms(raw, 2)
                    strict = gate.feed(raw_rms * IN_GAIN)
                    relative = raw_gate.feed(raw_rms)
                    ai_talking = log.now() < st["ai_last"] + 0.4
                    # 11-13: the model's own barge-in is set to low sensitivity (noise), so a clerk
                    # who carried on after a pause got talked over for seconds.  Yield ourselves.
                    if line.queued_sec() > 0 and raw_rms >= BARGE_RAW_RMS:
                        st["barge_ms"] += len(raw) // 16
                        if st["barge_ms"] >= BARGE_MS and not st["drop_turn"]:
                            log.event("barge_in", dropped_sec=round(line.queued_sec(), 2))
                            log.note("system", "callee talked over the assistant - assistant stopped")
                            mark_cut()
                            line.clear()
                            st["drop_turn"], st["ai_last"] = True, log.now()
                            if not st["gen"]:
                                await resolve_cut()     # the whole answer is in: say what was missed now
                    else:
                        # speech dips between syllables: decay instead of resetting
                        st["barge_ms"] = max(0, st["barge_ms"] - len(raw) // 32)
                    if ai_talking:
                        # our own voice echoes back on an analog line: old fixed gain and strict floor
                        passes, loud, gain = strict, gate.loud, IN_GAIN
                    else:
                        if raw_gate.loud:
                            agc.update(raw_rms)
                        passes, loud, gain = relative, raw_gate.loud, agc.gain
                    pcm8 = audioop.mul(raw, 2, gain)
                    if loud:
                        ms = len(pcm8) // 16
                        st["voiced_ms"] += ms
                        st["last_voiced"] = log.now()
                        if not ai_talking:
                            if not st["post_ai_ms"]:
                                st["post_ai_first"] = log.now()
                            st["post_ai_ms"] += ms
                        if st["waiting"]:
                            st["wait_voiced"] += ms
                    pcm16, st["rs_in"] = audioop.ratecv(pcm8, 2, 1, 8000, 16000, st["rs_in"])
                    log.audio("them", pcm16)          # the black box keeps what was really on the line
                    if not st["opened"] and pregreet:
                        continue      # the "hello" that opened the gate is not sent: the greeting is already playing
                    if not passes:
                        pcm16 = b"\0" * len(pcm16)   # background only: the model hears silence
                    await session.send_realtime_input(audio=types.Blob(data=pcm16, mime_type="audio/pcm;rate=16000"))
                return "hangup", line.ended_by or "callee"

            async def downlink():
                while True:
                    async for m in session.receive():
                        if m.usage_metadata:
                            log.add_usage(_usage(m.usage_metadata), "ai")
                        if m.voice_activity and m.voice_activity.voice_activity_type:
                            # the model's own view of "the callee is talking": transcripts only arrive
                            # once a whole turn is over, far too late for the silence logic
                            start = m.voice_activity.voice_activity_type == types.VoiceActivityType.ACTIVITY_START
                            st["callee_turn"], st["heard_at"] = start, log.now()
                            log.event("callee_activity", start=start)
                        if m.go_away:
                            log.event("go_away", time_left=m.go_away.time_left)
                        if m.tool_call:
                            for fc in m.tool_call.function_calls:
                                log.event("tool_call", name=fc.name, args=fc.args)
                                result = {"ok": True}
                                keys = ""
                                if tool_handlers and fc.name in tool_handlers:
                                    result = await tool_handlers[fc.name](fc.args or {}) or result
                                elif fc.name == "press_keys":
                                    keys, why = press_check((fc.args or {}).get("digits", ""),
                                                            line.answered.is_set(), st.get("keys", 0))
                                    if why:
                                        result = {"ok": False, "error": why}
                                        log.event("press_refused", reason=why)
                                await session.send_tool_response(function_responses=[
                                    types.FunctionResponse(id=fc.id, name=fc.name, response=result)])
                                if fc.name == "wait_for_human":
                                    start_waiting("tool")
                                elif fc.name == "press_keys" and keys:
                                    st["keys"] = st.get("keys", 0) + sum(c not in "wW" for c in keys)
                                    line.press(keys)
                                    log.note("ai", f"pressed {keys}")
                                elif fc.name == "end_call":
                                    log.note("ai", "hung up")
                                    await asyncio.sleep(line.queued_sec() + 0.8)
                                    # 11-13: let the other side say their "好，掰掰" instead of cutting
                                    # the line the instant our goodbye ends; stop once they go quiet
                                    t_hang = log.now() + HANGUP_GRACE_MAX
                                    await asyncio.sleep(HANGUP_GRACE)
                                    while log.now() < t_hang and log.now() - st["last_voiced"] < 0.7:
                                        await asyncio.sleep(0.2)
                                    await line.hangup()
                                    return "hangup", "assistant"
                        sc = m.server_content
                        if not sc:
                            continue
                        if sc.interrupted:
                            log.event("interrupted", dropped_sec=round(line.queued_sec(), 2))
                            log.ai_turn_end("interrupted")
                            mark_cut()
                            line.clear()
                        if sc.model_turn:
                            st["gen"] = True
                            rec = turn_rec(st["turn_no"])
                            for part in sc.model_turn.parts:
                                if part.inline_data and part.inline_data.data:
                                    rec["audio"] += len(part.inline_data.data) / 48000   # 24 kHz 16-bit
                        if sc.model_turn and not st["waiting"] and not st["drop_turn"]:
                            for part in sc.model_turn.parts:
                                if part.inline_data and part.inline_data.data:
                                    pcm8, st["rs_out"] = audioop.ratecv(part.inline_data.data, 2, 1, 24000, 8000, st["rs_out"])
                                    if st["held"] is not None and not st["opened"]:
                                        st["held"].append(pcm8)
                                        continue
                                    if not rec["start"]:
                                        rec["start"] = ai_head()
                                    log.audio("ai", audioop.ratecv(pcm8, 2, 1, 8000, 16000, None)[0], at=ai_head())
                                    line.play(pcm8)
                                    st["ai_last"] = ai_head()
                                    st["post_ai_ms"] = 0
                                    rec["end"], rec["queued"] = ai_head(), rec["queued"] + len(pcm8) / 16000
                        if sc.input_transcription and sc.input_transcription.text:
                            text = sc.input_transcription.text
                            log.transcript("them", text)
                            n = word_chars(text)
                            st["heard_chars"] += n
                            # waiting ends on a person's words, not on any sound: hold prompts,
                            # menus and transfer ringback used to unmute the assistant (10-27)
                            step = wait_step(text, n, waiting=st["waiting"], recall=st["recall"],
                                             opened=st["opened"], answered=line.answered.is_set())
                            if step == "hold":
                                log.event("hold_phrase", text=text[:40])
                            elif step == "unmute":
                                await human_back(text)
                            elif step == "start":
                                start_waiting("hold_phrase")
                        if sc.output_transcription and sc.output_transcription.text:
                            log.transcript("ai", sc.output_transcription.text)
                            turn_rec(st["turn_no"])["text"] += sc.output_transcription.text
                        if sc.turn_complete or sc.interrupted:
                            st["drop_turn"], st["barge_ms"] = False, 0
                            st["gen"], st["turn_no"] = False, st["turn_no"] + 1
                            for k in [k for k in st["turns"] if k < st["turn_no"] - 3]:
                                del st["turns"][k]
                            if st["cut"]:
                                await resolve_cut()
                        if sc.turn_complete:
                            log.event("turn_complete")
                            log.ai_turn_end("turn_complete")

            tasks = {asyncio.create_task(uplink()), asyncio.create_task(downlink()), asyncio.create_task(watchdog())}
            aux = [asyncio.create_task(kickoff()), asyncio.create_task(opener()), asyncio.create_task(recaller())]
            if inject is not None:
                aux.append(asyncio.create_task(injector()))
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                result = ("unknown", "")
                for t in done:
                    if t.exception():
                        raise t.exception()
                    result = t.result() or result
                return result
            finally:
                for t in list(tasks) + aux:
                    t.cancel()
                if not line.ended.is_set():
                    await line.hangup()
