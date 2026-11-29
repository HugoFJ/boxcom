# -*- coding: utf-8 -*-
"""BoxCom training simulator engine.

Wraps two unchanged boxcom_core.BoxCore instances: the trainee's box and a
simulated signalman at the other box. Adds a message bus between them, a
simulated train for each line, the training scenarios and the feedback that
explains a refused press.

Plain Python, no browser imports: the web page (Pyodide) and the CPython tests
drive it the same way. Time is supplied by the caller in seconds.

Licence: GPL v2.
"""

from __future__ import print_function

import json
import random
import re

import boxcom_core as bc

NAMES = {"A": "SHED END", "B": "CRS"}
FULL_NAMES = {"A": "Shed End", "B": "Cornwall Road Station"}
A_SENDS = bc.UP                     # Up = Shed End (A) offers to CRS (B)
SWITCH_BOX = "B"                    # only CRS can be switched out

SCENARIOS = [
    ("send", "Send a train",
     "Offer a train to the other box, send it through the section and close the block."),
    ("receive", "Receive a train",
     "Accept a train from the other box, give Line Clear, and clear the block once it has passed."),
    ("both", "Trains both ways",
     "Send a train while the other box sends one to you. The two sequences overlap."),
    ("cancel_send", "Cancel a train you have offered",
     "Your train has been accepted, but it will not run. Cancel it."),
    ("cancel_recv", "Receive a cancellation",
     "You accept a train and give Line Clear, then the other box cancels it."),
    ("obs_send", "Send Obstruction Danger",
     "While a train is on its way to you, the line is reported obstructed."),
    ("obs_recv", "Receive Obstruction Danger",
     "While you are sending a train, the other box reports an obstruction."),
    ("close", "Close and reopen CRS",
     "Switch CRS out for one-person working, then open it again. Closing always starts at CRS."),
]
SCENARIO_IDS = [s[0] for s in SCENARIOS]

# Bell codes as tapped, by the core's bell names.
BELL_CODES = {"CA": "1", "TES": "2", "TOS": "2-1", "OBS": "6", "CANCEL": "3-5",
              "CL0": "2-3", "CL1": "3-1", "CL2": "1-3", "CL3": "3-2", "CL4": "3", "CL5": "2-2-1",
              "CLOSE": "5-5-7", "OPEN": "5-5-5"}
TAP_GAP_DEFAULT_S = 0.5             # group gap when there are too few beats to judge the rhythm
TAP_END_S = 1.1                     # silence that ends a code

LATENCY_S = 0.3                     # message delivery time
RUN_S = 14.0                        # time for a train to pass through the section
TAIL_S = 1.5                        # from arrival to "passed complete, tail lamp seen"
HAZARD_S = 12.0                     # obstruction cleared this long after it is in force


class Train(object):
    def __init__(self, line, k, name):
        self.line, self.k, self.name = line, k, name
        self.state = "waiting"          # waiting | running | arrived | stopped | failed
        self.start = None
        self.pos = 0.0
        self.arrived_at = None

    def tail_seen(self, now):
        return self.state == "arrived" and now >= self.arrived_at + TAIL_S


class Sim(object):
    def __init__(self, user_box, scenario, now=0.0, seed=None, fast=False):
        if user_box not in ("A", "B"):
            raise ValueError("user_box must be A or B")
        if scenario not in SCENARIO_IDS:
            raise ValueError("unknown scenario %s" % scenario)
        self.rng = random.Random(seed)
        self.fast = fast                # tests: no reaction delays
        self.scenario = scenario
        self.t0 = now
        self.ub = user_box
        self.bb = "B" if user_box == "A" else "A"
        self.pname = NAMES[self.bb]

        def make(box):
            sends = A_SENDS if box == "A" else (bc.DOWN if A_SENDS == bc.UP else bc.UP)
            peer = "B" if box == "A" else "A"
            return bc.BoxCore(box, sends, peer_name=NAMES[peer], switch_out_box=SWITCH_BOX,
                              switch_out_name=NAMES[SWITCH_BOX] if box != SWITCH_BOX else None)
        self.user = make(self.ub)
        self.bot = make(self.bb)
        self.cores = (self.user, self.bot)

        self.bus = []                   # (due, suffix, payload)
        self.bells = []                 # (sample, code) for the trainee's box
        self.coach = []                 # feedback lines, newest last
        self.alerts = []                # scenario messages (text, kind)
        self.feedback, self.feedback_until = None, 0.0
        self.wrong = 0
        self.complete_at = None
        self.taps = []                  # beat times of the code being tapped
        self.heard, self.heard_until = None, 0.0
        self.heard_log = []             # neutral coach lines ("Heard 3-1: ...")
        self.tap_ctx = None             # prefix for feedback on a tapped code

        self.trains = {}                # line -> Train
        self.pending = None             # (action, due) for the simulated signalman
        self.bot_call_at = None
        self.counts = dict(user_sent=0, user_cancelled=0, user_received=0,
                           user_cancel_recv=0, obs_cleared=0, reopened=0)
        self.prev = {}

        # scenario plan
        self.user_target = None         # class the trainee is to send
        self.bot_queue = []             # classes the simulated signalman will send
        self.bot_start_at = None        # when it may start (None = on trigger)
        self.bot_trigger = None         # trainee's sending state that starts it
        self.fail_train = False         # cancel_send: trainee's train will not run
        self.bot_cancel = False         # cancel_recv: the signalman cancels its train
        self.bot_cancel_at = None
        self.hazard = None              # None | "reported" | "in_force" | "cleared"
        self.hazard_clear_at = None
        self.hazard_at = None
        self.bot_obs_at = None
        self.closed_at = None           # close: when closed working was reached
        self.reopen = False

        s = scenario
        rnd = lambda: self.rng.randint(0, 5)
        if s in ("send", "cancel_send", "obs_recv", "both"):
            self.user_target = rnd()
        if s in ("receive", "cancel_recv", "obs_send"):
            self.bot_queue = [rnd()]
            self.bot_start_at = now + (0.5 if fast else 3.0)
        if s == "both":
            self.bot_queue = [rnd()]
            self.bot_trigger = self.rng.choice([bc.S_OFFERED, bc.S_ACCEPTED, bc.S_TES_SENT])
        self.fail_train = s == "cancel_send"
        self.bot_cancel = s == "cancel_recv"

        for c in self.cores:
            c.set_connected(True, now)
            c.start(now)
        self._beats(now)
        for c in self.cores:            # both instruments start at Normal
            c.selector(bc.NORMAL, now)
        self._flush(now)
        self._deliver(now + 10.0)       # settle the opening instrument states
        self._flush(now)
        self.bells = []
        self._snapshot()
        self._alert(self.brief(), "brief")

    # ------------------------------------------------------------ text
    def brief(self):
        p, me = FULL_NAMES[self.bb], FULL_NAMES[self.ub]
        s = self.scenario
        if s == "send":
            return "You are at %s. Send a %s to %s." % (me, self._cls(self.user_target), p)
        if s == "receive":
            return "You are at %s. %s will offer you a train." % (me, p)
        if s == "both":
            return "You are at %s. Send a %s to %s. %s will send you a train at the same time." % (
                me, self._cls(self.user_target), p, p)
        if s == "cancel_send":
            return "You are at %s. Offer a %s to %s. It will not run, and you will cancel it." % (
                me, self._cls(self.user_target), p)
        if s == "cancel_recv":
            return "You are at %s. %s will offer you a train, then cancel it." % (me, p)
        if s == "obs_send":
            return "You are at %s. %s will offer you a train. Watch for a report from the line." % (me, p)
        if s == "obs_recv":
            return "You are at %s. Send a %s to %s." % (me, self._cls(self.user_target), p)
        if s == "close":
            if self.ub == SWITCH_BOX:
                return "You are at %s. Switch the box out, then open it again." % me
            return "You are at %s. %s will ask to switch out. Agree, then help it open again." % (me, p)
        return ""

    def _cls(self, k):
        return "Class %d %s train" % (k, self.user.classes[k][0].title())

    def _alert(self, text, kind="info"):
        self.alerts.append((text, kind))

    def _fb(self, text, now):
        if self.tap_ctx:
            text = "%s %s" % (self.tap_ctx, text)
        self.feedback, self.feedback_until = text, now + 6.0
        self.coach.append(text)
        self.wrong += 1

    # ------------------------------------------------------------ plumbing
    def _beats(self, now):
        for c in self.cores:
            c.receive("heartbeat/%s" % c.peer, "1", False, now)

    def _flush(self, now):
        for c in self.cores:
            out, bells, notes = c.drain()
            for suffix, payload, retained in out:
                self.bus.append((now + LATENCY_S, suffix, payload))
            if c is self.user:
                for kind, code in bells:
                    if code == "STRIKE":
                        continue
                    sample = "C" if kind == "send" else ("B" if self.ub == "A" else "BH")
                    self.bells.append((sample, code))
                for n in notes:
                    if n.startswith("Crossed"):
                        self.coach.append("Your Call Attention crossed with %s's. Call again." % self.pname)

    def _deliver(self, now):
        due = [m for m in self.bus if m[0] <= now]
        self.bus = [m for m in self.bus if m[0] > now]
        for _, suffix, payload in due:
            for c in self.cores:
                c.receive(suffix, payload, False, now)

    def _snapshot(self):
        for c in self.cores:
            self.prev[c.box] = (c.s_state, c.r_state, c.obs, c.sw)

    # ------------------------------------------------------------ main loop
    def tick(self, now):
        if self.taps and now - self.taps[-1] >= max(TAP_END_S, 2.0 * self.tap_gap(self.taps)):
            self._decode_taps(now)
        self._deliver(now)
        self._beats(now)
        for c in self.cores:
            c.tick(now)
        self._flush(now)
        self._trains(now)
        self._scenario(now)
        if self.complete_at is None:
            self._bot(now)
        self._flush(now)
        self._track(now)

    def _track(self, now):
        u = self.user
        ps, pr, po, psw = self.prev[u.box]
        if ps == bc.S_AWAIT_NORMAL and u.s_state == bc.S_IDLE:
            self.counts["user_sent" if u.s_end == "tos" else "user_cancelled"] += 1
            self.user_target = None
        if pr == bc.R_AWAIT_NORMAL and u.r_state == bc.R_IDLE:
            self.counts["user_received" if u.r_end == "tos" else "user_cancel_recv"] += 1
        if pr == bc.R_CANCEL_IN and u.r_state == bc.R_IDLE:
            self.counts["user_cancel_recv"] += 1
        if po != bc.O_NONE and u.obs == bc.O_NONE:
            self.counts["obs_cleared"] += 1
        if psw != bc.SW_IN and u.sw == bc.SW_IN and self.closed_at is not None:
            self.counts["reopened"] += 1
        self._snapshot()
        if self.complete_at is None and self._goal() and self._quiet():
            self.complete_at = now
            self._alert("Exercise complete.", "done")

    def _goal(self):
        c, s = self.counts, self.scenario
        return {"send": c["user_sent"] >= 1,
                "receive": c["user_received"] >= 1,
                "both": c["user_sent"] >= 1 and c["user_received"] >= 1,
                "cancel_send": c["user_cancelled"] >= 1,
                "cancel_recv": c["user_cancel_recv"] >= 1,
                "obs_send": c["obs_cleared"] >= 1,
                "obs_recv": c["obs_cleared"] >= 1,
                "close": c["reopened"] >= 1}[s]

    def _quiet(self):
        for c in self.cores:
            if (c.s_state != bc.S_IDLE or c.r_state != bc.R_IDLE or c.obs != bc.O_NONE
                    or c.sw != bc.SW_IN or c.commutator != bc.NORMAL or c.call in (bc.C_OUT, bc.C_IN)):
                return False
        return not self.bus

    # ------------------------------------------------------------ trains
    def _trains(self, now):
        for c in self.cores:
            line = c.send_line
            tr = self.trains.get(line)
            if c.s_state in (bc.S_OFFERED, bc.S_WITHDRAW, bc.S_ACCEPTED, bc.S_CANCEL_SENT) and tr is None:
                self.trains[line] = tr = Train(line, c.s_class, c.classes[c.s_class][0])
            if tr is None:
                continue
            if c.s_state in (bc.S_TES_SENT, bc.S_IN_SECTION, bc.S_TOS_IN, bc.S_FAULT) and tr.state == "waiting":
                tr.state, tr.start = "running", now
            if tr.state == "running":
                tr.pos = min(1.0, (now - tr.start) / RUN_S)
                if tr.pos >= 1.0:
                    tr.state, tr.arrived_at = "arrived", now
            if c.obs != bc.O_NONE and tr.state in ("running", "waiting"):
                tr.state = "stopped"
            if c.s_state == bc.S_IDLE and c.obs == bc.O_NONE:
                del self.trains[line]
            elif c.s_state in (bc.S_AWAIT_NORMAL,) and c.s_end == "cancel":
                tr.state = "failed"

    # ------------------------------------------------------------ scenario events
    def _scenario(self, now):
        u, b, p = self.user, self.bot, self.pname
        s = self.scenario
        # both ways: the other box starts its train at a chosen point of ours
        if s == "both" and self.bot_start_at is None and self.bot_queue:
            order = [bc.S_OFFERED, bc.S_ACCEPTED, bc.S_TES_SENT]
            if u.s_state in order and order.index(u.s_state) >= order.index(self.bot_trigger):
                self.bot_start_at = now + (0.0 if self.fast else self.rng.uniform(0.5, 2.5))
        # cancel_send: the train will not run once Line Clear is given
        if s == "cancel_send" and self.fail_train is True and u.s_state == bc.S_ACCEPTED and u.authority():
            self.fail_train = "failed"
            tr = self.trains.get(u.send_line)
            if tr:
                tr.state = "failed"
            self._alert("Control: the %s has failed and will not run. Cancel it: CALL ATTENTION, "
                        "then CANCEL TRAIN." % self.user.classes[self.user_target][0].title(), "event")
        # cancel_recv: the other box cancels after Line Clear
        if s == "cancel_recv" and self.bot_cancel is True and b.s_state == bc.S_ACCEPTED and b.authority():
            self.bot_cancel = "due"
            self.bot_cancel_at = now + (0.0 if self.fast else 4.0)
        # obs_send: obstruction reported once Line Clear is given for the incoming train
        if s == "obs_send" and self.hazard is None and u.obs == bc.O_NONE:
            if self.hazard_at is None and u.r_state == bc.R_ACCEPTED and u.commutator == bc.LINE_CLEAR:
                self.hazard_at = now + (0.0 if self.fast else self.rng.uniform(2.0, 6.0))
            elif self.hazard_at is not None and now >= self.hazard_at \
                    and u.r_state in (bc.R_ACCEPTED, bc.R_TES_IN, bc.R_IN_SECTION):
                self.hazard = "reported"
                self._alert("Your lookout reports a fallen tree across the line in the section. "
                            "Send OBSTRUCTION DANGER now.", "event")
        if s == "obs_send" and self.hazard == "reported" and u.obs == bc.O_IN_FORCE:
            self.hazard, self.hazard_clear_at = "in_force", now + (1.0 if self.fast else HAZARD_S)
        # obs_recv: the other box raises it while our train is accepted with Line Clear
        if s == "obs_recv" and self.hazard is None and u.s_state == bc.S_ACCEPTED and u.authority():
            if self.bot_obs_at is None:
                self.bot_obs_at = now + (0.0 if self.fast else self.rng.uniform(2.0, 6.0))
        if s == "obs_recv" and self.hazard == "reported" and b.obs == bc.O_IN_FORCE and u.obs != bc.O_NONE:
            self.hazard, self.hazard_clear_at = "in_force", now + (1.0 if self.fast else HAZARD_S)
            self.user_target = None
            self._alert("%s sends Obstruction Danger: an obstruction has been reported in the section."
                        % FULL_NAMES[self.bb], "event")
        if self.hazard == "in_force" and now >= self.hazard_clear_at:
            self.hazard = "cleared"
            if s == "obs_send":
                self._alert("The tree has been removed and the line examined. Restore your instrument "
                            "to NORMAL, then confirm with OBSTRUCTION DANGER.", "event")
            else:
                self._alert("%s reports the line is clear again. Restore your instrument to NORMAL, "
                            "then confirm with OBSTRUCTION DANGER." % FULL_NAMES[self.bb], "event")
        # close: note when closed working is reached
        if s == "close" and self.closed_at is None and u.closed_working() and b.closed_working():
            self.closed_at = now
            self._alert("Closed working established: CRS is switched out. Now open it again.", "event")

    # ------------------------------------------------------------ simulated signalman
    def _delay(self, action):
        if self.fast:
            return 0.0
        kind, arg = action
        if arg == "call" or arg == "obstruction":
            return self.rng.uniform(1.0, 2.0)
        return self.rng.uniform(1.5, 3.0)

    def _bot(self, now):
        want = self._bot_want(now)
        if want is None:
            self.pending = None
            return
        if self.pending is None or self.pending[0] != want:
            self.pending = (want, now + self._delay(want))
            return
        if now < self.pending[1]:
            return
        kind, arg = want
        self.pending = None
        if kind == "press":
            ok = self.bot.press(arg, now)
            if ok and arg == "call":
                self.bot_call_at = now
            if ok and arg.startswith("class"):
                self.bot_queue.pop(0)
            if ok and arg == "obstruction" and self.bot.obs_raised_here and self.hazard is None:
                self.hazard = "reported"
        else:
            self.bot.selector(arg, now)

    def _bot_want(self, now):
        b, u = self.bot, self.user
        P = lambda x: ("press", x)
        S = lambda x: ("sel", x)
        # obstruction
        if self.bot_obs_at is not None and now >= self.bot_obs_at and b.obs == bc.O_NONE \
                and self.hazard is None and u.s_state in (bc.S_ACCEPTED, bc.S_TES_SENT, bc.S_IN_SECTION):
            return P("obstruction")
        if b.obs == bc.O_UNACK:
            return P("obstruction")
        if b.obs == bc.O_IN_FORCE:
            if self.hazard not in ("cleared", None):
                return None
            if b.commutator != bc.NORMAL:
                return S(bc.NORMAL)
            if not b.my_clear:
                return P("obstruction")
            return None
        # box switch
        if self.scenario == "close":
            w = self._bot_switch(now)
            if w is not False:
                return w
        if b.sw != bc.SW_IN:
            return None
        if b.crossed_until and now < b.crossed_until:
            return None
        if b.call == bc.C_IN:
            return P("call")
        # receiving line
        r = b.r_state
        if r == bc.R_OFFERED:
            return P("rxclass%d" % b.r_class)
        if r == bc.R_ACCEPTED:
            if b.commutator == bc.TRAIN_ON_LINE:
                return S(bc.NORMAL)
            if b.commutator == bc.NORMAL:
                return S(bc.LINE_CLEAR)
        if r == bc.R_TES_IN:
            return P("tes_ack")
        if r == bc.R_IN_SECTION:
            if b.commutator != bc.TRAIN_ON_LINE:
                return S(bc.TRAIN_ON_LINE)
            tr = self.trains.get(b.recv_line)
            if tr is not None and tr.tail_seen(now):
                if b.call == bc.C_READY:
                    return P("tos")
                if b.call == bc.C_IDLE:
                    return P("call")
        if r == bc.R_AWAIT_NORMAL:
            return S(bc.NORMAL)
        if r == bc.R_CANCEL_IN:
            return P("cancel_ack")
        if r in (bc.R_CONFLICT, bc.R_FAULT):
            return S(bc.NORMAL) if b.commutator != bc.NORMAL else P("cancel_ack")
        # sending line
        s = b.s_state
        if s == bc.S_TOS_IN:
            return P("tos_ack")
        if s == bc.S_ACCEPTED and self.bot_cancel == "due" and now >= self.bot_cancel_at:
            if b.call == bc.C_READY:
                return P("cancel")
            if b.call == bc.C_IDLE:
                return P("call")
            return self._ring_again(now)
        if s == bc.S_ACCEPTED and b.authority() and self.bot_cancel is False:
            return P("tes")
        if s in (bc.S_CONFLICT, bc.S_FAULT):
            return P("cancel")
        if s == bc.S_IDLE and self.bot_queue and self.bot_start_at is not None and now >= self.bot_start_at:
            if b.call == bc.C_READY:
                return P("class%d" % self.bot_queue[0])
            if b.call == bc.C_IDLE:
                return P("call")
            return self._ring_again(now)
        if b.call == bc.C_OUT:
            return self._ring_again(now)
        return None

    def _ring_again(self, now):
        b = self.bot
        if b.call == bc.C_OUT and self.bot_call_at is not None and now - self.bot_call_at > 15.0:
            return ("press", "call")
        return None

    def _bot_switch(self, now):
        """Simulated signalman's box switch actions. False = nothing to do here."""
        b, u = self.bot, self.user
        P = lambda x: ("press", x)
        S = lambda x: ("sel", x)
        if b.sw == bc.SW_PEER_CLOSING:
            return P("key_out")
        if b.sw == bc.SW_PEER_OPENING:
            return P("key_in")
        if b.i_switch:
            # the simulated signalman is at CRS and does the closing
            if b.sw == bc.SW_IN and self.closed_at is None and self._quiet():
                if self.bot_start_at is None:
                    self.bot_start_at = now + (0.0 if self.fast else 4.0)
                if now >= self.bot_start_at:
                    return P("key_out")
                return None
            if b.sw == bc.SW_OUT:
                if self.closed_at is None:
                    return S(bc.LINE_CLEAR) if b.commutator == bc.NORMAL else None
                if now - self.closed_at < (0.0 if self.fast else 8.0):
                    return None
                if b.commutator != bc.NORMAL:
                    return S(bc.NORMAL)
                if b.remote_instr == bc.NORMAL:
                    return P("key_in")
                return None
            return None if b.sw != bc.SW_IN else False
        # the simulated signalman is at Shed End and agrees
        if b.sw == bc.SW_OUT:
            if self.closed_at is None:
                return S(bc.LINE_CLEAR) if b.commutator == bc.NORMAL else None
            if b.remote_instr == bc.NORMAL and b.commutator != bc.NORMAL:
                return S(bc.NORMAL)
            return None
        return False

    # ------------------------------------------------------------ trainee input
    def press(self, button, now):
        """Trainee presses a panel button. Returns True if it did something."""
        u = self.user
        if self.complete_at is not None:
            self.feedback, self.feedback_until = "Exercise complete. Choose another or press Start again.", now + 4.0
            return False
        if button == "tap":
            self.taps.append(now)
            return True
        last = u.last_press.get(button)
        if button != "tap" and last is not None and now - last < u.double_press_s \
                and not (button == "call" and u.call == bc.C_OUT):
            return False                                    # bounce: ignored silently
        why = self._intercept(button, now)
        if why:
            self._fb(why, now)
            return False
        ok = u.press(button, now)
        if not ok and button != "tap":
            self._fb(u.refusal if (u.refusal and now < u.refusal_until) else self._explain(button, now), now)
        self._flush(now)
        return ok

    def selector(self, pos, now):
        u = self.user
        if self.complete_at is not None:
            return False
        if pos == bc.NORMAL and u.obs == bc.O_IN_FORCE and self.hazard in ("reported", "in_force"):
            self._fb("The line is still obstructed. Keep TRAIN ON LINE until it has been cleared.", now)
            return False
        ok = u.selector(pos, now)
        if not ok and pos != u.commutator:
            self._fb(self._explain_sel(pos), now)
        elif ok and pos == bc.TRAIN_ON_LINE and u.obs == bc.O_NONE and u.sw == bc.SW_IN \
                and u.r_state not in (bc.R_IN_SECTION, bc.R_TES_IN):
            self._fb("Train On Line is set after you acknowledge Train Entering Section. "
                     "Return the instrument to NORMAL.", now)
        self._flush(now)
        return ok

    def _intercept(self, button, now):
        u, p = self.user, self.pname
        if button.startswith("class") and u._can_offer():
            k = int(button[5:])
            if self.user_target is None:
                if self.scenario in ("send", "both", "cancel_send", "obs_recv"):
                    return "You have no more trains to send in this exercise."
                return "In this exercise %s sends the train. Wait for %s to call you." % (p, p)
            if k != self.user_target:
                return "Your train is Class %d, %s. Press CLASS %d, or tap %s." % (
                    self.user_target, u.classes[self.user_target][0].title(), self.user_target,
                    BELL_CODES[u.classes[self.user_target][1]])
        if button == "tes" and self.fail_train == "failed" and u.s_state == bc.S_ACCEPTED:
            return "This train will not run. Cancel it: CALL ATTENTION, then CANCEL TRAIN."
        tr = self.trains.get(u.recv_line)
        if button == "tos" and u.r_state == bc.R_IN_SECTION and u.commutator == bc.TRAIN_ON_LINE \
                and not (tr and tr.tail_seen(now)):
            return ("The train has not cleared the section yet. Wait until it has passed complete, "
                    "with its tail lamp, before Train Out of Section.")
        if button == "call" and u.r_state == bc.R_IN_SECTION and u.commutator == bc.TRAIN_ON_LINE \
                and not (tr and tr.tail_seen(now)) and u.call == bc.C_IDLE \
                and not self._user_needs_call():
            return ("The train is still in the section. Wait until it has passed complete before "
                    "calling for Train Out of Section.")
        if button == "obstruction":
            if u.obs == bc.O_NONE and self.hazard is None:
                return ("OBSTRUCTION DANGER is only for an obstruction on the line, and none has been "
                        "reported in this exercise.")
            if u.obs == bc.O_IN_FORCE and self.hazard in ("reported", "in_force") and u.commutator == bc.NORMAL:
                return "The line is still obstructed. Wait until it has been cleared before confirming."
        if button in ("key_in", "key_out") and self.scenario != "close":
            return "The box switch is not used in this exercise."
        return None

    def _user_needs_call(self):
        """Trainee has another reason to Call Attention (own train to offer or cancel)."""
        u = self.user
        if self.user_target is not None and u.s_state == bc.S_IDLE:
            return True
        return u.s_state == bc.S_ACCEPTED and self.fail_train == "failed"

    def _explain(self, button, now):
        u, p = self.user, self.pname
        if u.obs == bc.O_UNACK:
            return "Obstruction Danger has been received. Acknowledge it with OBSTRUCTION DANGER first."
        if u.obs == bc.O_IN_FORCE and button != "obstruction":
            return "Obstruction Danger is in force. Everything else waits until it is cleared."
        if u.sw != bc.SW_IN and button not in ("key_in", "key_out"):
            return "The box is switched out. Block bells and buttons are not used in closed working."
        if button == "call":
            return "Call Attention is not available at this moment."
        if button.startswith("class"):
            k = int(button[5:])
            if u.s_state != bc.S_IDLE and u.s_class is not None and u.s_class != k:
                return "You already have a train on this line. One train at a time."
            if u.s_state == bc.S_ACCEPTED:
                return ("The train has been accepted, so it cannot be withdrawn now. To stop it, "
                        "CALL ATTENTION, then CANCEL TRAIN.")
            if u.s_state != bc.S_IDLE:
                return "You already have a train on this line. One train at a time."
            if u.call == bc.C_IN:
                return "%s is calling you. Answer with CALL ATTENTION first." % p
            if u.call == bc.C_OUT:
                return "Wait for %s to answer your Call Attention before offering the train." % p
            if u.call == bc.C_ANSWERED:
                return "You answered %s's call. Let %s go first, then call for your own train." % (p, p)
            return "Press CALL ATTENTION first, and offer the train once %s answers." % p
        if button.startswith("rxclass"):
            if u.r_state == bc.R_OFFERED:
                return "That is not the class offered. Press the flashing class button."
            if u.r_state == bc.R_IDLE:
                return "These buttons show trains offered to you. Nothing has been offered yet."
            return "The train has already been accepted."
        if button == "tes":
            if u.s_state == bc.S_ACCEPTED:
                return "No Line Clear yet. Wait for %s to set its instrument to LINE CLEAR." % p
            if u.s_state == bc.S_OFFERED:
                return "The train has not been accepted yet. Wait for %s to accept it." % p
            if u.s_state in (bc.S_TES_SENT, bc.S_IN_SECTION):
                return "Train Entering Section has already been sent."
            return "There is no accepted train to send. Offer one first."
        if button == "tes_ack":
            return "Nothing to acknowledge: %s has not sent Train Entering Section." % p
        if button == "tos":
            if u.r_state in (bc.R_ACCEPTED, bc.R_TES_IN):
                return "The train has not entered the section yet."
            if u.r_state == bc.R_IN_SECTION and u.commutator != bc.TRAIN_ON_LINE:
                return "Set your instrument to TRAIN ON LINE first."
            if u.r_state == bc.R_IN_SECTION and u.call != bc.C_READY:
                if u.call == bc.C_OUT:
                    return "Wait for %s to answer your Call Attention, then send Train Out of Section." % p
                return ("Call Attention comes before Train Out of Section (2-1). Press CALL ATTENTION and "
                        "wait for %s to answer." % p)
            if u.r_state in (bc.R_TOS_SENT, bc.R_AWAIT_NORMAL):
                return "Train Out of Section has already been sent."
            return "There is no train in the section to clear."
        if button == "tos_ack":
            return "Nothing to acknowledge: %s has not sent Train Out of Section." % p
        if button == "cancel":
            if u.s_state in (bc.S_TES_SENT, bc.S_IN_SECTION, bc.S_TOS_IN):
                return "The train has entered the section and can no longer be cancelled."
            if u.s_state == bc.S_ACCEPTED:
                if u.call == bc.C_OUT:
                    return "Wait for %s to answer your Call Attention, then press CANCEL TRAIN." % p
                return ("Call Attention comes before Cancelling (3-5). Press CALL ATTENTION and wait for "
                        "%s to answer." % p)
            if u.s_state == bc.S_OFFERED:
                return ("The train has not been accepted. To withdraw the offer, press the amber class "
                        "button again.")
            return "There is no accepted train to cancel."
        if button == "cancel_ack":
            return "Nothing to acknowledge: %s has not cancelled a train." % p
        if button == "obstruction":
            if u.obs == bc.O_IN_FORCE and u.commutator != bc.NORMAL:
                return "Restore your instrument to NORMAL first, then confirm with OBSTRUCTION DANGER."
            if u.obs == bc.O_IN_FORCE and u.my_clear:
                return "You have confirmed. Waiting for %s to confirm." % p
        return "Not available at this stage."

    def _explain_sel(self, pos):
        u, p = self.user, self.pname
        if u.obs != bc.O_NONE:
            return "Obstruction Danger is in force. No Line Clear can be given."
        if u.sw == bc.SW_OUT and pos == bc.LINE_CLEAR:
            return "Turn the instrument to NORMAL first, then LINE CLEAR."
        if pos == bc.LINE_CLEAR:
            if u.r_state == bc.R_OFFERED:
                return "Accept the train first (press the flashing class button), then give Line Clear."
            if u.r_state == bc.R_IDLE:
                return "No train has been offered to you. Line Clear is given only for an accepted train."
            if u.r_state == bc.R_ACCEPTED and u.commutator == bc.TRAIN_ON_LINE:
                return "Turn the instrument to NORMAL first, then LINE CLEAR."
            if u.r_state in (bc.R_TES_IN, bc.R_IN_SECTION, bc.R_TOS_SENT):
                return "The train is in the section. The instrument stays at TRAIN ON LINE."
            if u.r_state in (bc.R_AWAIT_NORMAL, bc.R_CANCEL_IN):
                return "That train is finished. Restore the instrument to NORMAL."
        if pos == bc.NORMAL:
            if u.r_state in (bc.R_TES_IN, bc.R_IN_SECTION, bc.R_TOS_SENT):
                return ("The train is in the section. Keep TRAIN ON LINE until Train Out of Section "
                        "has been acknowledged.")
            if u.r_state == bc.R_ACCEPTED:
                return "Line Clear has been given. Only a cancellation from %s releases it." % p
            if u.r_state == bc.R_CANCEL_IN:
                return "Acknowledge the cancellation first (ACK CANCEL)."
        return "The instrument cannot be moved there now."

    # ------------------------------------------------------------ bell tapper
    def _code(self, button):
        """Bell code sent by a button, or None."""
        u = self.user
        if button.startswith("rxclass"):
            return BELL_CODES[u.classes[int(button[7:])][1]]
        if button.startswith("class"):
            return BELL_CODES[u.classes[int(button[5:])][1]]
        return {"call": "1", "tes": "2", "tes_ack": "2", "tos": "2-1", "tos_ack": "2-1",
                "cancel": "3-5", "cancel_ack": "3-5", "obstruction": "6",
                "key_out": "5-5-7", "key_in": "5-5-5"}.get(button)

    def _meaning(self, code):
        u = self.user
        for k in sorted(u.classes):
            if BELL_CODES.get(u.classes[k][1]) == code:
                return "Class %d %s" % (k, u.classes[k][0].title())
        return {"1": "Call Attention", "2": "Train Entering Section", "2-1": "Train Out of Section",
                "3-5": "Cancelling", "6": "Obstruction Danger", "5-5-7": "Closing of signal box",
                "5-5-5": "Opening of signal box"}.get(code)

    def tap_gap(self, times):
        """Gap that separates groups, judged from the trainee's own beat."""
        iv = [b - a for a, b in zip(times, times[1:])]
        if len(iv) < 2:
            return TAP_GAP_DEFAULT_S
        return max(0.3, min(0.9, 1.8 * min(iv)))

    def tapped_so_far(self):
        if not self.taps:
            return ""
        return bc.BoxCore.decode_taps(self.taps, self.tap_gap(self.taps))

    def _decode_taps(self, now):
        code = self.tapped_so_far()
        self.taps = []
        if self.complete_at is not None or not code:
            return
        meaning = self._meaning(code)
        if meaning is None:
            self._fb("Heard %s. That is not a bell code used here." % code, now)
            return
        button, why = self._interpret(code)
        self.tap_ctx = "Heard %s (%s)." % (code, meaning)
        try:
            if why:
                self._fb(why, now)
                return
            before = len(self.bells)
            ok = self.press(button, now)
            # the beats have already sounded as they were tapped: drop the replayed recording
            self.bells[before:] = [x for x in self.bells[before:] if x[0] != "C"]
        finally:
            self.tap_ctx = None
        if ok:
            self.heard, self.heard_until = "Heard %s: %s" % (code, meaning), now + 2.5
            self.heard_log.append(self.heard)

    def _interpret(self, code):
        """A tapped code read in context, as a signalman hears it.
        Returns (button, None) or (None, reason)."""
        u = self.user
        if code == "1":
            return "call", None
        if code == "6":
            return "obstruction", None
        if code == "2":
            return ("tes_ack" if u.r_state == bc.R_TES_IN else "tes"), None
        if code == "2-1":
            return ("tos_ack" if u.s_state == bc.S_TOS_IN else "tos"), None
        if code == "3-5":
            return ("cancel_ack" if u.r_state == bc.R_CANCEL_IN else "cancel"), None
        if code == "5-5-7":
            return "key_out", None
        if code == "5-5-5":
            return "key_in", None
        k = [k for k in u.classes if BELL_CODES.get(u.classes[k][1]) == code][0]
        if u.r_state == bc.R_OFFERED:
            if u.r_class == k:
                return "rxclass%d" % k, None                    # repeating the code accepts
            if not (u.call == bc.C_READY and u.s_state == bc.S_IDLE):
                return None, ("%s offered Class %d. Repeat its code, %s, to accept it." % (
                    self.pname, u.r_class, BELL_CODES[u.classes[u.r_class][1]]))
        if u.s_state == bc.S_OFFERED and u.s_class == k:
            return None, ("The train is already offered and waiting to be accepted. To withdraw it, "
                          "press the amber class button.")
        return "class%d" % k, None

    # ------------------------------------------------------------ presentation
    def hint(self, now):
        text, kind = self._hint_text(now)
        if kind == "hint":
            if self.taps:
                return "Tapping: %s ..." % self.tapped_so_far(), "tap"
            if self.heard and now < self.heard_until:
                return self.heard, "heard"
        return text, kind

    def hint_bell(self, now):
        """Bell code for the step the guidance asks for, or None."""
        text, kind = self._hint_text(now)
        if kind != "hint" or self.taps or (self.heard and now < self.heard_until):
            return None
        return self._code(self._hint_button(text) or "")

    def _hint_button(self, text):
        """The button a guidance line asks for, if any."""
        H, u = text.upper(), self.user
        m = re.search(r"PRESS CLASS (\d)", H)
        if m:
            return "class" + m.group(1)
        if "FLASHING CLASS" in H and u.r_class is not None:
            return "rxclass%d" % u.r_class
        for words, b in (("ACK TRAIN ENTERING", "tes_ack"), ("ACK TRAIN OUT", "tos_ack"),
                         ("ACK CANCEL", "cancel_ack"), ("PRESS TRAIN ENTERING SECTION", "tes"),
                         ("PRESS TRAIN OUT OF SECTION", "tos"), ("PRESS CANCEL TRAIN", "cancel"),
                         ("PRESS OBSTRUCTION DANGER", "obstruction"),
                         ("CONFIRM WITH OBSTRUCTION DANGER", "obstruction"),
                         ("PRESS CALL ATTENTION", "call")):
            if words in H:
                return b
        return None

    def _hint_text(self, now):
        u, p = self.user, self.pname
        if self.feedback and now < self.feedback_until:
            return self.feedback, "feedback"
        if self.complete_at is not None:
            return "Exercise complete. Well done.", "done"
        tr = self.trains.get(u.recv_line)
        # scenario guidance that the core cannot know
        if self.hazard == "reported" and u.obs == bc.O_NONE and self.scenario == "obs_send":
            return "Obstruction reported: press OBSTRUCTION DANGER", "hint"
        if u.obs == bc.O_IN_FORCE and self.hazard in ("reported", "in_force") and not u.my_clear:
            return "Line obstructed: keep TRAIN ON LINE until it is cleared", "hint"
        if self.fail_train == "failed" and u.s_state == bc.S_ACCEPTED:
            if u.call == bc.C_IDLE:
                return "Train will not run: press CALL ATTENTION to cancel it", "hint"
            if u.call == bc.C_READY:
                return "%s answered: press CANCEL TRAIN" % p, "hint"
            if u.call == bc.C_OUT:
                return "Calling %s to cancel: wait for the answer" % p, "hint"
        if u.r_state == bc.R_IN_SECTION and u.commutator == bc.TRAIN_ON_LINE and u.call == bc.C_IDLE \
                and not (tr and tr.tail_seen(now)) and not self._user_needs_call():
            return "Train in section: wait until it has passed complete", "hint"
        idle = (u.s_state == bc.S_IDLE and u.r_state == bc.R_IDLE and u.call == bc.C_IDLE
                and u.obs == bc.O_NONE and u.commutator == bc.NORMAL)
        if self.scenario == "close" and self.closed_at is not None and u.sw == bc.SW_OUT:
            if u.i_switch and u.commutator != bc.NORMAL:
                return "Now open CRS: turn your instrument to NORMAL", "hint"
            if not u.i_switch and u.commutator != bc.NORMAL and self.bot.commutator == bc.NORMAL:
                return "CRS is opening: turn your instrument to NORMAL", "hint"
            if not u.i_switch and u.commutator != bc.NORMAL:
                return "Closed working: wait for CRS to open", "hint"
        if self.scenario == "close" and self.counts["reopened"] and idle:
            return "CRS open: block working resumed", "hint"
        if self.scenario == "close" and u.sw == bc.SW_IN and idle:
            if u.i_switch and self.closed_at is None:
                return "Turn the box switch key to OUT to switch CRS out", "hint"
            if not u.i_switch and self.closed_at is None:
                return "Wait for %s to ask to switch out" % p, "hint"
        if idle and self.user_target is None and self.bot_queue:
            return "Wait for %s to call you" % p, "hint"
        if idle and self.user_target is None and self.scenario != "close":
            return "Wait for %s" % p, "hint"
        if idle and self.user_target is not None and u.s_state == bc.S_IDLE:
            return "Press CALL ATTENTION to offer your Class %d train" % self.user_target, "hint"
        if u.call == bc.C_READY and u.s_state == bc.S_IDLE and self.user_target is not None \
                and not (u.r_state == bc.R_IN_SECTION and u.commutator == bc.TRAIN_ON_LINE
                         and tr and tr.tail_seen(now)):
            return "%s answered: press CLASS %d to offer the train" % (p, self.user_target), "hint"
        return u.hint(now), "hint"

    def _lamps(self, lamps, now):
        """Keep the lamps in step with the simulator's own guidance: a white lamp
        always means 'press this next'."""
        u = self.user
        tr = self.trains.get(u.recv_line)
        idle = u.s_state == bc.S_IDLE and u.r_state == bc.R_IDLE and u.obs == bc.O_NONE
        if self.complete_at is not None:
            for b in lamps:
                if lamps[b] in (bc.WHITE, bc.FLASH_WHITE):
                    lamps[b] = bc.OFF
            return
        if lamps.get("call") == bc.WHITE:
            nothing_to_send = idle and (self.user_target is None or self.scenario == "close")
            waiting_for_train = (u.r_state == bc.R_IN_SECTION and not (tr and tr.tail_seen(now))
                                 and not self._user_needs_call())
            if nothing_to_send or waiting_for_train:
                lamps["call"] = bc.OFF
        if self.fail_train == "failed" and u.s_state == bc.S_ACCEPTED:
            lamps["tes"] = bc.OFF
            if u.call == bc.C_IDLE:
                lamps["call"] = bc.WHITE
        if self.hazard == "reported" and self.scenario == "obs_send" and u.obs == bc.O_NONE:
            lamps["obstruction"] = bc.WHITE
        if u.obs == bc.O_IN_FORCE and self.hazard in ("reported", "in_force") and lamps.get("obstruction") == bc.WHITE:
            lamps["obstruction"] = bc.RED

    def frame(self, now):
        """Everything the page needs to draw, as a dict."""
        u = self.user
        v = u.view(now)
        hint, kind = self.hint(now)
        lamps = dict(v["lamps"])
        self._lamps(lamps, now)
        trains = []
        for line, tr in self.trains.items():
            trains.append({"line": line, "k": tr.k, "name": tr.name, "state": tr.state,
                           "pos": tr.pos, "from": "A" if line == A_SENDS else "B",
                           "tail": tr.tail_seen(now), "mine": line == u.send_line})
        elapsed = (self.complete_at if self.complete_at is not None else now) - self.t0
        return {
            "lamps": lamps, "dials": v["dials"], "selector": v["selector"],
            "send_line": u.send_line, "recv_line": u.recv_line,
            "box_switch": v["box_switch"], "box_lamp": v["box_lamp"],
            "hint": hint, "hint_kind": kind, "bell": self.hint_bell(now),
            "trains": trains,
            "complete": self.complete_at is not None,
            "wrong": self.wrong, "elapsed": int(elapsed),
            "target": self.user_target,
            "hazard": self.hazard,
        }

    def take(self):
        """Bells, coach lines and alerts since the last call."""
        out = {"bells": self.bells, "coach": self.coach, "alerts": self.alerts, "heard": self.heard_log}
        self.bells, self.coach, self.alerts, self.heard_log = [], [], [], []
        return out


# ---------------------------------------------------------------- page interface
_sim = None


def new(user_box, scenario, now, seed=None):
    global _sim
    _sim = Sim(user_box, scenario, now, seed=seed)
    return json.dumps(_sim.take())


def step(now):
    _sim.tick(now)
    f = _sim.frame(now)
    f.update(_sim.take())
    return json.dumps(f)


def press(button, now):
    _sim.press(button, now)
    return step(now)


def selector(pos, now):
    _sim.selector(pos, now)
    return step(now)


def bell_key():
    """The railway's bell codes for the key on the page: [[code, meaning], ...]."""
    cls = bc.BoxCore("A", A_SENDS).classes
    short = {0: "Light engine", 1: "Passenger", 2: "Branch pass.", 3: "Parcels / fish",
             4: "Freight", 5: "Empty stock"}
    rows = [["1", "Call attention"], ["2", "Train entering"], ["2-1", "Out of section"],
            ["3-5", "Cancelling"], ["6", "Obstruction"], ["", "Train classes"]]
    for k in sorted(cls):
        rows.append([BELL_CODES[cls[k][1]], "%d  %s" % (k, short.get(k, cls[k][0].title()))])
    rows += [["", "Signal box"], ["5-5-7", "Closing"], ["5-5-5", "Opening"]]
    return json.dumps(rows)


def scenarios():
    return json.dumps([{"id": i, "title": t, "blurb": b} for i, t, b in SCENARIOS])
