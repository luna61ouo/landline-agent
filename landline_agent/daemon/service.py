"""The agent daemon: turns call requests into calls, with approval in between.

Requesters (an AI, a script) can only ask.  Dialling happens here, after a
DialPermit was obtained from the allowlist, an approved ticket, auto mode
(allowlist off) or an authorized plugin.
"""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field

from ..config import Config
from ..domain import approval as ap
from ..domain import authorization as az
from ..domain.call_request import Invalid, ValidatedCallRequest, validate
from ..engine.call import place_call
from ..redact import describe
from .store import AllowList, TicketStore

MAX_REVISIONS = 5          # brief revisions per call while it waits for approval


@dataclass
class CallJob:
    call_id: str
    req: ValidatedCallRequest
    state: str                      # awaiting_approval | denied | expired | queued | calling | done | cancelled
    created: float = field(default_factory=time.time)
    permit_source: str | None = None
    result: dict | None = None
    task: asyncio.Task | None = None
    line: object | None = None
    inject: asyncio.Queue | None = None
    record: str | None = None
    origin: str = "requester"       # "requester" or "plugin:<name>"; the requester API only sees its own
    ticket_id: str | None = None    # the ticket currently standing for this call
    revisions: int = 0


def _private_dir(path) -> None:
    """Tokens, tickets, the allowlist and every call recording live here."""
    import os
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = path.stat()
    if st.st_uid != os.getuid():
        raise SystemExit(f"refusing data_dir {path}: owned by uid {st.st_uid}, not this user")
    if st.st_mode & 0o077:
        os.chmod(path, 0o700)
        print(f"WARNING: data_dir {path} was open to others ({oct(st.st_mode & 0o777)}); set to 0700", flush=True)


class AgentService:
    def __init__(self, cfg: Config, log=None):
        self.cfg = cfg
        self.log = log or (lambda *a, **k: print(time.strftime("%H:%M:%S"), *a, k, flush=True))
        _private_dir(cfg.data_dir)
        self.tickets = TicketStore(cfg.data_dir / "tickets.json")
        self.allowlist = AllowList(cfg.data_dir / "allowlist.json")
        self.jobs: dict[str, CallJob] = {}
        self.ticket_jobs: dict[str, str] = {}  # ticket id -> call id
        self.dial_lock = asyncio.Lock()        # one call at a time: there is one line
        self.req_listeners: set[asyncio.Queue] = set()
        self.approver_listeners: set[asyncio.Queue] = set()
        self.plugins = None                    # set by the loader

    # ------------------------------------------------------------ settings
    def settings(self) -> az.Settings:
        return az.Settings(allowlist_enabled=self.cfg.allowlist_enabled, allowlist=self.allowlist.numbers(),
                           bind_brief=self.cfg.bind_brief, authorized_plugins=self.cfg.dial_authority)

    def warnings(self) -> list[str]:
        return az.startup_warnings(self.settings())

    # ------------------------------------------------------------ events
    def _emit(self, listeners: set, ev: dict) -> None:
        ev = {"at": time.time(), **ev}
        for q in list(listeners):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass

    def _job_event(self, job: CallJob, **extra) -> None:
        self._emit(self.req_listeners, {"type": "call", "call_id": job.call_id, "state": job.state, **extra})

    # ------------------------------------------------------------ requester side
    def request(self, raw: dict) -> dict:
        v = validate(raw)
        if isinstance(v, Invalid):
            return {"ok": False, "state": "rejected", "errors": list(v.errors)}
        call_id = time.strftime("%m%d%H%M%S-") + secrets.token_hex(3)
        job = CallJob(call_id, v, "queued")
        self.jobs[call_id] = job
        decision = az.for_request(self.settings(), v.number)
        if isinstance(decision, az.DialPermit):
            self._start(job, decision)
            return {"ok": True, "call_id": call_id, "state": job.state, "permit": decision.source}
        job.state = "awaiting_approval"
        t = self._open_ticket(job, call_id)
        self._emit(self.approver_listeners, self._ticket_view(t))
        self.log("approval_requested", call=call_id)
        return {"ok": True, "call_id": call_id, "state": job.state, "expires": t.data.ask_until}

    def _open_ticket(self, job: CallJob, ticket_id: str) -> ap.Pending:
        v = job.req
        t = ap.open_ticket(ticket_id, v.number, v.label, v.purpose, v.brief, time.time(), self.cfg.ask_ttl)
        self.tickets.put(t)
        job.ticket_id = ticket_id
        self.ticket_jobs[ticket_id] = job.call_id
        return t

    def requester_job(self, call_id: str) -> CallJob | None:
        """Calls placed by plugins (an emergency call, say) are not the requester's
        business: it can neither see, steer nor cancel them."""
        job = self.jobs.get(call_id)
        return job if job and job.origin == "requester" else None

    def status(self, call_id: str) -> dict | None:
        job = self.jobs.get(call_id)
        if not job:
            return None
        self._refresh(job)
        out = {"call_id": call_id, "state": job.state, "number": job.req.number, "label": job.req.label,
               "permit": job.permit_source}
        if job.result:
            out["result"] = job.result
        return out

    def update_brief(self, call_id: str, brief: str) -> dict:
        """The requester revises the brief while the call waits for approval.

        bind_brief on:  the old ticket is withdrawn and a new one with a NEW id is
                        issued, so a button pressed on the old request can
                        never approve the new wording.
        bind_brief off: the brief changes, the ticket stays (approval covers the
                        number and purpose, not the wording).
        At most MAX_REVISIONS per call, so a requester cannot keep a request
        alive forever or flood the approver."""
        job = self.jobs.get(call_id)
        if not job or job.state != "awaiting_approval":
            return {"ok": False, "error": "only a call awaiting approval can be revised"}
        if job.revisions >= MAX_REVISIONS:
            return {"ok": False, "error": f"at most {MAX_REVISIONS} revisions; cancel and ask again"}
        v = validate({"number": job.req.number, "brief": brief, "label": job.req.label,
                      "purpose": job.req.purpose, "max_sec": job.req.max_sec})
        if isinstance(v, Invalid):
            return {"ok": False, "errors": list(v.errors)}
        job.req = v
        job.revisions += 1
        if self.cfg.bind_brief:
            old_id = job.ticket_id
            old = self.tickets.get(old_id) if old_id else None
            if isinstance(old, ap.Pending):
                self.tickets.put(ap.Expired(old.data))
                t = self._open_ticket(job, f"{call_id}-r{job.revisions}")
                self._emit(self.approver_listeners, {**self._ticket_view(t), "revised": True, "replaces": old_id})
        return {"ok": True, "state": job.state, "reissued": self.cfg.bind_brief}

    async def cancel(self, call_id: str) -> dict:
        job = self.jobs.get(call_id)
        if not job:
            return {"ok": False, "error": "no_such_call"}
        if job.state in ("awaiting_approval", "queued"):
            job.state = "cancelled"
            t = self.tickets.get(job.ticket_id) if job.ticket_id else None
            if isinstance(t, (ap.Pending, ap.Approved)):
                self.tickets.put(ap.Expired(t.data))
            self._job_event(job)
            return {"ok": True, "state": job.state}
        if job.state == "calling" and job.line is not None:
            await job.line.hangup()
            return {"ok": True, "state": "hanging_up"}
        return {"ok": False, "error": f"cannot cancel in state {job.state}"}

    def say(self, call_id: str, text: str) -> dict:
        """Supervisor note into a live call (2026-10-24), sent to the voice model
        as an aside it must not read out.

        On a call a human approved with bind_brief on, a note could change what
        gets said after the approval, so it is refused unless the operator set
        [approval].say_on_approved = true.  Allowlisted and auto calls had no
        brief review to begin with and keep the feature."""
        job = self.jobs.get(call_id)
        text = " ".join(str(text).split())[:400]
        if not job or job.state != "calling" or job.inject is None:
            return {"ok": False, "error": "call is not live"}
        if job.permit_source == "ticket" and self.cfg.bind_brief and not self.cfg.say_on_approved:
            return {"ok": False, "error": "this call was approved for a fixed brief; notes are off "
                                          "([approval].say_on_approved)"}
        if not text:
            return {"ok": False, "error": "empty text"}
        job.inject.put_nowait(f"（後台主管提示，只給你看、不要念出來：{text}）")
        self.log("supervisor_say", call=call_id, chars=len(text))
        return {"ok": True}

    # ------------------------------------------------------------ approver side
    @staticmethod
    def _ticket_view(t: ap.Ticket) -> dict:
        d = t.data
        return {"type": "approval", "ticket_id": d.ticket_id, "state": type(t).__name__.lower(),
                "number": d.number, "label": d.label, "purpose": d.purpose, "brief": d.brief,
                "brief_sha256": ap.brief_hash(d.brief), "expires": d.ask_until}

    def pending(self) -> list[dict]:
        out = []
        for t in list(self.tickets.tickets.values()):
            t2 = ap.refresh(t, time.time())
            if t2 is not t:
                self.tickets.put(t2)
            if isinstance(t2, ap.Pending):
                out.append(self._ticket_view(t2))
        return out

    def decide(self, ticket_id: str, approve: bool, decided_by: str, brief_sha256: str | None = None) -> dict:
        """brief_sha256: the hash of the brief the approver was shown (front-ends
        send it).  If it does not match the ticket, nothing is decided."""
        if not self.settings().allowlist_enabled:
            return {"ok": False, "error": "approval is disabled (allowlist off)"}
        t = self.tickets.get(ticket_id)
        if t is None:
            return {"ok": False, "error": "no_such_ticket"}
        if brief_sha256 is not None:
            shown = str(brief_sha256).lower()
            if len(shown) < 12 or not ap.brief_hash(t.data.brief).startswith(shown):
                return {"ok": False, "error": "brief_mismatch: the request changed, look at the latest one"}
        now = time.time()
        t2 = ap.decide(t, approve, decided_by or "approver", now, self.cfg.use_ttl)
        changed = t2 is not t and type(t2) is not type(ap.refresh(t, now))
        self.tickets.put(t2)
        job = self.jobs.get(self.ticket_jobs.get(ticket_id, ""))
        current = job is not None and job.ticket_id == ticket_id and job.state == "awaiting_approval"
        if isinstance(t2, ap.Approved) and current:
            # the approval is used when the line is ours, so use_ttl also covers
            # time spent queued behind another call
            self._start(job, ticket_id=ticket_id)
        elif isinstance(t2, (ap.Denied, ap.Expired)) and current:
            job.state = "denied" if isinstance(t2, ap.Denied) else "expired"
            self._job_event(job)
        self.log("decision", ticket=ticket_id, approve=approve, by=decided_by, state=type(t2).__name__)
        return {"ok": True, "state": type(t2).__name__.lower(), "changed": changed}

    def _refresh(self, job: CallJob) -> None:
        if job.state != "awaiting_approval":
            return
        t = self.tickets.get(job.ticket_id) if job.ticket_id else None
        t2 = ap.refresh(t, time.time()) if t else None
        if isinstance(t2, ap.Expired):
            self.tickets.put(t2)
            job.state = "expired"
            self._job_event(job)

    async def expiry_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            for job in list(self.jobs.values()):
                self._refresh(job)

    # ------------------------------------------------------------ dialling
    def _start(self, job: CallJob, permit: az.DialPermit | None = None, *, ticket_id: str | None = None,
               **call_opts) -> None:
        source = permit.source if permit is not None else "ticket"
        job.state, job.permit_source = "queued", source
        self._job_event(job, permit=source)
        job.task = asyncio.create_task(self._run(job, permit, call_opts, ticket_id))

    def _permit_from_ticket(self, job: CallJob, ticket_id: str) -> az.DialPermit | None:
        now = time.time()
        t = ap.refresh(self.tickets.get(ticket_id), now)
        c = ap.consume(t, job.req.number, job.req.brief, now, self.cfg.bind_brief)
        if isinstance(c, ap.Consumed):
            self.tickets.put(c)
            return az.from_ticket(c)
        if isinstance(t, ap.Approved):
            self.tickets.put(ap.Expired(t.data))
        elif t is not None:
            self.tickets.put(t)
        job.state = "expired" if "expired" in c.reason or isinstance(t, ap.Expired) else "denied"
        job.result = {"reason": c.reason}
        self._job_event(job)
        return None

    async def _run(self, job: CallJob, permit: az.DialPermit | None, call_opts: dict,
                   ticket_id: str | None = None) -> None:
        async with self.dial_lock:
            if job.state == "cancelled":
                return
            if permit is None:
                permit = self._permit_from_ticket(job, ticket_id or "")
                if permit is None:
                    return
            job.state = "calling"
            self._job_event(job)
            line = call_opts.pop("line", None) or self._make_line()
            job.line = line
            try:
                call_opts.setdefault("nudge_after", self.cfg.nudge_after)
                call_opts.setdefault("quiet_after", self.cfg.quiet_after)
                if "inject" not in call_opts:
                    call_opts["inject"] = job.inject = asyncio.Queue()
                log = await place_call(self.cfg, permit, job.req, line=line, **call_opts)
                m = log.meta
                job.result = {"end_reason": m.get("end_reason"), "ended_by": m.get("ended_by"),
                              "duration_sec": m.get("duration_sec"), "record": str(log.dir),
                              "transcript": (log.dir / "transcript.txt").read_text(encoding="utf-8")}
            except Exception as e:
                job.result = {"end_reason": "error", "error": describe(e)}
            job.state = "done"
            job.line = job.inject = None
            self._job_event(job, end_reason=job.result.get("end_reason"))
            with (self.cfg.data_dir / "requests.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps({"call_id": job.call_id, "number": job.req.number, "label": job.req.label,
                                    "purpose": job.req.purpose, "permit": job.permit_source,
                                    "end_reason": job.result.get("end_reason"), "at": time.time()},
                                   ensure_ascii=False) + "\n")

    def _make_line(self):
        from ..lines.hub import HubLine
        return HubLine(self.cfg.hub_url, self.cfg.secret(self.cfg.hub_token_file))

    # ------------------------------------------------------------ plugins
    def plugin_call(self, plugin: str, raw_request: dict, **call_opts) -> dict:
        """Entry point for authorized plugins (see plugins.py)."""
        v = validate(raw_request) if not call_opts.pop("skip_number_format", False) else None
        if isinstance(v, Invalid):
            return {"ok": False, "errors": list(v.errors)}
        if v is None:
            v = ValidatedCallRequest(raw_request["number"], raw_request["brief"], raw_request.get("label", plugin),
                                     raw_request.get("purpose", plugin), int(raw_request.get("max_sec", 300)))
        permit = az.for_plugin(self.settings(), plugin, v.number)
        if isinstance(permit, az.NotAuthorized):
            return {"ok": False, "error": permit.reason}
        call_id = time.strftime("%m%d%H%M%S-") + secrets.token_hex(3)
        job = CallJob(call_id, v, "queued", origin=f"plugin:{plugin}")
        self.jobs[call_id] = job
        self._start(job, permit, **call_opts)
        return {"ok": True, "call_id": call_id}
