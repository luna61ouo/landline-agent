"""Regression tests for the 2026-12-07 security review."""
import asyncio
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from landline_agent import config as config_mod
from landline_agent import redact
from landline_agent.__main__ import _token
from landline_agent.daemon import service as svc_mod
from landline_agent.domain import approval as ap
from landline_agent.domain.call_request import validate
from landline_agent.domain.number import is_regular, normalize
from landline_agent.voice.gemini_live import KEYS_PER_CALL, press_check

GOOD = {"number": "02-1234-5678", "brief": "問營業時間", "label": "某某餐廳", "purpose": "問今天幾點開"}


class Numbers(unittest.TestCase):
    def test_international_prefixes_are_not_regular(self):
        for raw in ("0021234567", "0091234567", "0026834002", "00212345678", "+1 650 555 0100"):
            with self.subTest(raw=raw):
                self.assertFalse(is_regular(normalize(raw)))

    def test_country_code_with_trunk_zero(self):
        self.assertEqual(normalize("+886 (0)7 123 4567"), "071234567")
        self.assertEqual(normalize("+886 2 1234 5678"), "0212345678")
        self.assertEqual(normalize("00886-912-345-678"), "0912345678")

    def test_full_width_digits_fold_other_scripts_refused(self):
        self.assertEqual(normalize("０２１２３４５６７８"), "0212345678")
        self.assertEqual(normalize("02١٢٣٤٥٦٧٨"), "")          # Arabic-Indic: not dialled as-is
        self.assertFalse(is_regular(normalize("02١٢٣٤٥٦٧٨")))

    def test_length_and_premium(self):
        self.assertFalse(is_regular("02123456"))                  # 8 digits: incomplete
        self.assertTrue(is_regular("031234567"))                  # 9 digits: Hsinchu etc.
        self.assertTrue(is_regular("0912345678"))
        self.assertFalse(is_regular("0204123456"))
        self.assertFalse(is_regular("0209123456"))
        self.assertFalse(isinstance(validate({**GOOD, "number": "002 1234567"}), type(validate(GOOD))))


class Keys(unittest.TestCase):
    def test_no_keys_before_answer(self):
        self.assertEqual(press_check("1", False, 0)[0], "")

    def test_limits(self):
        self.assertEqual(press_check("1w2", True, 0), ("1w2", None))
        self.assertIsNotNone(press_check("1" * 17, True, 0)[1])
        self.assertIsNotNone(press_check("12", True, KEYS_PER_CALL - 1)[1])
        self.assertEqual(press_check("abc", True, 0)[0], "")


class Redact(unittest.TestCase):
    def test_bearer_and_known_secret_are_removed(self):
        redact.remember("s3cr3t-token-value-123")
        text = ("ContentTypeError(RequestInfo(headers=<CIMultiDictProxy('Authorization': "
                "'Bearer s3cr3t-token-value-123')>)) and again s3cr3t-token-value-123")
        out = redact.scrub(text)
        self.assertNotIn("s3cr3t", out)

    def test_describe_never_uses_repr(self):
        class Boom(Exception):
            status = 500

            def __repr__(self):
                return "Boom(headers={'Authorization': 'Bearer abcdefghijkl'})"

            def __str__(self):
                return "500, message='bad'"
        d = redact.describe(Boom())
        self.assertIn("500", d)
        self.assertNotIn("abcdefghijkl", d)


class Tokens(unittest.TestCase):
    def test_new_token_is_private(self):
        p = Path(tempfile.mkdtemp()) / "sub" / "tok"
        _token(p)
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)

    def test_token_writable_by_others_is_refused(self):
        p = Path(tempfile.mkdtemp()) / "tok"
        p.write_text("planted")
        os.chmod(p, 0o666)
        with self.assertRaises(SystemExit):
            _token(p)


class FakeLog:
    def __init__(self, d):
        self.dir = d
        (d / "transcript.txt").write_text("ok", encoding="utf-8")
        self.meta = {"end_reason": "hangup", "ended_by": "assistant", "duration_sec": 1.0}


class Approval(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "config.toml").write_text('[principal]\nname = "Alex"\n', encoding="utf-8")
        self.cfg = config_mod.load(self.tmp / "config.toml")
        self.dialled = []

        async def fake_place_call(cfg, permit, req, line=None, **kw):
            self.dialled.append((permit.number, permit.source, req.brief))
            return FakeLog(self.tmp)

        for p in (mock.patch.object(svc_mod, "place_call", fake_place_call),
                  mock.patch.object(svc_mod.AgentService, "_make_line", lambda self: object())):
            p.start()
            self.addCleanup(p.stop)

    def svc(self, **kw):
        return svc_mod.AgentService(replace(self.cfg, **kw), log=lambda *a, **k: None)

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0)

    async def test_decision_must_match_the_brief_shown(self):
        s = self.svc()
        cid = s.request(GOOD)["call_id"]
        r = s.decide(cid, True, "human", brief_sha256="0" * 16)
        self.assertFalse(r["ok"])
        sha = s.pending()[0]["brief_sha256"]
        self.assertTrue(s.decide(cid, True, "human", brief_sha256=sha[:12])["ok"])
        await self.settle()
        self.assertEqual(len(self.dialled), 1)

    async def test_revisions_are_limited(self):
        s = self.svc()
        cid = s.request(GOOD)["call_id"]
        for i in range(svc_mod.MAX_REVISIONS):
            self.assertTrue(s.update_brief(cid, f"v{i}")["ok"])
        self.assertFalse(s.update_brief(cid, "one more")["ok"])
        self.assertEqual(len(s.pending()), 1)

    async def test_plugin_calls_are_invisible_to_the_requester(self):
        s = self.svc(dial_authority=frozenset({"emergency"}))
        r = s.plugin_call("emergency", {"number": "110", "brief": "x"}, skip_number_format=True)
        self.assertIsNone(s.requester_job(r["call_id"]))
        mine = s.request(GOOD)["call_id"]
        self.assertIsNotNone(s.requester_job(mine))

    async def test_say_is_off_on_approved_calls(self):
        s = self.svc()
        cid = s.request(GOOD)["call_id"]
        job = s.jobs[cid]
        job.state, job.permit_source, job.inject = "calling", "ticket", asyncio.Queue()
        self.assertFalse(s.say(cid, "改成取消訂位")["ok"])
        s2 = self.svc(say_on_approved=True)
        cid2 = s2.request(GOOD)["call_id"]
        j2 = s2.jobs[cid2]
        j2.state, j2.permit_source, j2.inject = "calling", "ticket", asyncio.Queue()
        self.assertTrue(s2.say(cid2, "對方說的是明天")["ok"])

    async def test_approval_expires_while_queued_behind_another_call(self):
        s = self.svc(use_ttl=0)
        cid = s.request(GOOD)["call_id"]
        await s.dial_lock.acquire()                 # another call holds the line
        s.decide(cid, True, "human")
        await asyncio.sleep(0.02)
        s.dial_lock.release()
        await self.settle()
        self.assertEqual(self.dialled, [])
        self.assertEqual(s.status(cid)["state"], "expired")

    async def test_error_result_has_no_credentials(self):
        async def boom(cfg, permit, req, line=None, **kw):
            raise RuntimeError("Authorization: Bearer abcdefghijklmnop")
        s = self.svc()
        s.allowlist.add("0212345678", "x")
        with mock.patch.object(svc_mod, "place_call", boom):
            cid = s.request(GOOD)["call_id"]
            await self.settle()
        self.assertNotIn("abcdefghijklmnop", str(s.status(cid)))


if __name__ == "__main__":
    unittest.main()
