# -*- coding: utf-8 -*-
"""BoxCom core: the block communications state machine for one signal box.

Plain Python, no JMRI or MQTT imports. Runs unchanged under Jython 2.7
(inside JMRI) and CPython 2.7/3 (for the test harness).

The core never talks to the outside world itself. The adapter feeds it
events and drains three outputs after every call:

    core.outbox  list of (topic_suffix, payload, retained)   -> publish
    core.bells   list of (kind, code)  kind 'send' | 'recv'  -> play
    core.log     list of text lines                          -> log
and asks for the presentation with core.view(now).

Topic suffixes are relative to "blockcom/<pair-id>/".

Licence: GPL v2.
"""

from __future__ import print_function

# ---------------------------------------------------------------- constants
UP, DOWN = "up", "down"
NORMAL, LINE_CLEAR, TRAIN_ON_LINE = "NORMAL", "LINE_CLEAR", "TRAIN_ON_LINE"

# call layer (box level)
C_IDLE, C_OUT, C_IN, C_READY, C_ANSWERED = "IDLE", "CALL_OUT", "CALL_IN", "READY_TO_OFFER", "ANSWERED"

# sending line (this box offers trains)
S_IDLE, S_OFFERED, S_WITHDRAW, S_ACCEPTED = "IDLE", "OFFERED", "WITHDRAW_PENDING", "ACCEPTED"
S_TES_SENT, S_IN_SECTION, S_TOS_IN, S_AWAIT_NORMAL = "TES_SENT", "IN_SECTION", "TOS_RECEIVED", "AWAIT_NORMAL"
S_CANCEL_SENT, S_CONFLICT, S_FAULT = "CANCEL_SENT", "CONFLICT", "FAULT"

# receiving line (this box accepts trains; owns the commutator)
R_IDLE, R_OFFERED, R_ACCEPTED, R_TES_IN = "IDLE", "OFFERED", "ACCEPTED", "TES_RECEIVED"
R_IN_SECTION, R_TOS_SENT, R_AWAIT_NORMAL = "IN_SECTION", "TOS_SENT", "AWAIT_NORMAL"
R_CANCEL_IN, R_CONFLICT, R_FAULT = "CANCEL_RECEIVED", "CONFLICT", "FAULT"

# box switch (switching out one box for one-person working)
SW_IN, SW_CLOSING, SW_OUT, SW_OPENING = "IN", "CLOSING", "OUT", "OPENING"
SW_PEER_CLOSING, SW_PEER_OPENING = "PEER_CLOSING", "PEER_OPENING"

# obstruction danger
O_NONE, O_UNACK, O_IN_FORCE = "NONE", "UNACKNOWLEDGED", "IN_FORCE"

# lamp colours used by view()
# Steady amber = sent by us, waiting for a reply; flashing amber = sent to us, waiting
# for our reply; red = danger or abnormal only (flashing red: Obstruction Danger received).
OFF, WHITE, AMBER, RED, GREEN = "off", "white", "amber", "red", "green"
FLASH_AMBER, FLASH_RED, FLASH_WHITE = "flash_amber", "flash_red", "flash_white"
_PRIORITY = {OFF: 0, GREEN: 1, WHITE: 2, AMBER: 3, RED: 4, FLASH_AMBER: 5, FLASH_WHITE: 6, FLASH_RED: 7}

# Sending side (left of the panel): class0..5 offer, tes sends TES, tos_ack acknowledges
# TOS, cancel cancels. Receiving side (right): rxclass0..5 show the class offered and
# accept it, tes_ack acknowledges TES, tos sends TOS, cancel_ack acknowledges a cancel.
# Each button has one meaning, so trains in both directions at once stay unambiguous.
# "accept" is kept for older panels and the console.
BUTTONS = ["call", "class0", "class1", "class2", "class3", "class4", "class5",
           "rxclass0", "rxclass1", "rxclass2", "rxclass3", "rxclass4", "rxclass5",
           "accept", "tes", "tes_ack", "tos", "tos_ack", "cancel", "cancel_ack", "obstruction"]

DEFAULT_CLASSES = {
    0: ("LIGHT ENGINES / BRAKE VANS", "CL0"),
    1: ("PASSENGER", "CL1"),
    2: ("BRANCH PASSENGER", "CL2"),
    3: ("PARCELS / MAIL / FISH", "CL3"),
    4: ("FREIGHT / MINERAL", "CL4"),
    5: ("EMPTY COACHING STOCK", "CL5"),
}


def _upper(c, new):
    """Return the more urgent of two lamp colours."""
    return new if _PRIORITY[new] > _PRIORITY[c] else c


class BoxCore(object):
    """State machine for one box of a BoxCom pair."""

    def __init__(self, box, sending_line, classes=None, peer_name="PEER",
                 crossed_flash_s=3.0, double_press_s=1.0, heartbeat_expiry_s=30.0,
                 call_timeout_s=120.0, repress_blink_s=0.3, repress_blinks=1,
                 switch_out_box="B", switch_out_name=None,
                 tap_group_gap_s=0.45, tap_end_s=1.2):
        if box not in ("A", "B"):
            raise ValueError("box must be 'A' or 'B'")
        self.box = box
        self.peer = "B" if box == "A" else "A"
        self.send_line = sending_line
        self.recv_line = DOWN if sending_line == UP else UP
        self.classes = classes or DEFAULT_CLASSES
        self.peer_name = peer_name
        self.crossed_flash_s = crossed_flash_s
        self.double_press_s = double_press_s
        self.heartbeat_expiry_s = heartbeat_expiry_s
        self.call_timeout_s = call_timeout_s
        # Switch-out: only switch_out_box may close; the other box agrees.
        self.sw_box = switch_out_box
        self.i_switch = (switch_out_box == box)
        self.sw_name = switch_out_name or (peer_name if not self.i_switch else "this box")
        self.sw = SW_IN
        self.closed_seen = False        # closed working reached since switching out
        # Bell tapper: beat times of the code being tapped. Decoded locally once
        # the tapping stops; only Call Attention (one beat) is acted on for now.
        self.taps = []
        self.tap_group_gap_s, self.tap_end_s = tap_group_gap_s, tap_end_s
        self.refusal, self.refusal_until = None, 0.0
        self.call_since = 0.0
        # Re-pressing an unanswered Call Attention blinks it amber/dark:
        # repress_blinks dark phases of repress_blink_s each, then steady amber.
        self.repress_blink_s = repress_blink_s
        self.repress_blinks = repress_blinks
        self.rang_again_at = None

        self.outbox, self.bells, self.log = [], [], []

        self.call = C_IDLE
        self.crossed_until = 0.0
        self.last_press = {}

        self.s_state, self.s_class, self.s_sent_at = S_IDLE, None, 0.0
        # Contact lost with a train in section: the route is held until the
        # signalmen clear the fault (no track detectors to prove it clear).
        self.fault_holds_route = False
        self.r_state, self.r_class = R_IDLE, None
        self.s_end = self.r_end = None          # how a line reached AWAIT_NORMAL: "tos" or "cancel"
        # Restart rule: a train may still be in section, so the commutator
        # starts at Train On Line. The signalman restores it to Normal.
        self.commutator = TRAIN_ON_LINE
        self.remote_instr = None        # peer's commutator (our sending line)
        self.remote_instr_fresh = False  # received live (not retained) this session

        self.obs, self.obs_raised_here = O_NONE, False
        self.my_clear, self.peer_clear = False, False

        self.connected = False
        self.peer_status = None
        self.peer_beat_at = None
        self.healthy = False
        self._started = False

    # ------------------------------------------------------------ helpers
    def _pub(self, suffix, payload, retained=False):
        self.outbox.append((suffix, payload, retained))

    def _pulse(self, action, line=None):
        t = "sensor/%s/%s" % (self.box, action) + ("/" + line if line else "")
        self._pub(t, "ACTIVE")
        self._pub(t, "INACTIVE")

    def _bell(self, kind, code):
        if code:
            self.bells.append((kind, code))

    def _note(self, text):
        self.log.append(text)

    def _class_code(self, k):
        return self.classes.get(k, ("CLASS %s" % k, None))[1]

    def _publish_instrument(self):
        self._pub("state/%s/instrument/%s" % (self.box, self.recv_line), self.commutator, True)

    def start(self, now):
        """Call once after the adapter is ready. Publishes the local instrument."""
        self._started = True
        self._publish_instrument()
        self._note("BoxCom %s started: sending %s, receiving %s" % (self.box, self.send_line, self.recv_line))

    # --------------------------------------------------------- health
    def set_connected(self, connected, now):
        self.connected = connected
        self._update_health(now)

    def _update_health(self, now):
        beat_ok = self.peer_beat_at is not None and (now - self.peer_beat_at) <= self.heartbeat_expiry_s
        healthy = self.connected and self.peer_status != "OFFLINE" and beat_ok
        if healthy == self.healthy:
            return
        self.healthy = healthy
        if healthy:
            self._note("Contact with %s established" % self.peer_name)
            return
        self._note("Contact with %s lost" % self.peer_name)
        if self.sw in (SW_CLOSING, SW_PEER_CLOSING):
            self.sw = SW_IN
        elif self.sw in (SW_OPENING, SW_PEER_OPENING):
            self.sw = SW_OUT
        # Unaccepted exchanges are void; accepted ones latch a fault for
        # the signalmen to resolve. Authority survives only for a train
        # already in section (TES sent), until the fault is cleared.
        self.call = C_IDLE
        if self.s_state in (S_OFFERED, S_WITHDRAW):
            self.s_state, self.s_class = S_IDLE, None
        elif self.s_state != S_IDLE:
            if self.s_state != S_FAULT:
                self.fault_holds_route = self.s_state in (S_TES_SENT, S_IN_SECTION)
            self.s_state = S_FAULT
        if self.r_state == R_OFFERED:
            self.r_state, self.r_class = R_IDLE, None
        elif self.r_state != R_IDLE:
            self.r_state = R_FAULT
        self.remote_instr_fresh = False

    def tick(self, now):
        self._sync_closed()
        if self.taps and now - self.taps[-1] >= self.tap_end_s:
            self._tap_decode(now)
        if self.crossed_until and now >= self.crossed_until:
            self.crossed_until = 0.0
        if self.rang_again_at is not None and (self.call != C_OUT or now - self.rang_again_at
                                               >= (2 * self.repress_blinks - 1) * self.repress_blink_s):
            self.rang_again_at = None
        # An answered call that leads nowhere lapses; Call Attention again.
        if self.call in (C_READY, C_ANSWERED) and now - self.call_since > self.call_timeout_s:
            self.call = C_IDLE
            self._note("Call Attention lapsed")
        self._update_health(now)

    # --------------------------------------------------------- operator
    def press(self, button, now):
        """A panel button press. Returns True if it did anything."""
        if button == "tap":
            return self.tap(now)
        last = self.last_press.get(button)
        self.last_press[button] = now
        # Bounce guard. Not for Call Attention while our call is unanswered:
        # every press rings again, however quick (the sequence is not reset).
        ring_again = button == "call" and self.call == C_OUT
        if not ring_again and last is not None and (now - last) < self.double_press_s:
            self._note("Ignored repeat press of %s" % button)
            return False
        if self.sw != SW_IN and button not in ("obstruction", "key_in", "key_out"):
            return False                              # comms inhibited while switched out / switching
        if button == "call":
            return self._press_call(now)
        if button.startswith("class"):
            return self._press_class(int(button[5:]), now)
        if button.startswith("rxclass"):
            k = int(button[7:])
            return self.r_class == k and self._press_accept(now)   # press the lit class to accept
        handler = getattr(self, "_press_" + button, None)
        return handler(now) if handler else False

    # ------------------------------------------------------ bell tapper
    def tap(self, now):
        """One beat on the bell tapper. Clacks locally at once; the code is
        decoded when the tapping stops (see tick)."""
        self.taps.append(now)
        self._bell("send", "STRIKE")
        return True

    @staticmethod
    def decode_taps(times, group_gap_s):
        """Beat times -> bell code string, e.g. [0, .2, .4, 1.0] -> '3-1'."""
        if not times:
            return ""
        groups, n = [], 1
        for a, b in zip(times, times[1:]):
            if b - a > group_gap_s:
                groups.append(n); n = 1
            else:
                n += 1
        groups.append(n)
        return "-".join(str(g) for g in groups)

    def _tap_decode(self, now):
        code = self.decode_taps(self.taps, self.tap_group_gap_s)
        self.taps = []
        self._note("Tapper: %s" % code)
        if code != "1":
            return self._refuse("Tapped %s: the tapper sends Call Attention (1) only, for now" % code, now)
        before = len(self.bells)
        done = self.press("call", now)
        # The beat has already clacked as it was tapped: drop the replayed recording.
        self.bells[before:] = [x for x in self.bells[before:] if x != ("send", "CA")]
        if not done:
            return self._refuse("Call Attention not available now", now)
        return True

    # ------------------------------------------------------ switch-out
    def switched_out(self):
        """True while the switching box is closed (one-person working)."""
        return self.sw in (SW_OUT, SW_OPENING, SW_PEER_OPENING)

    def closed_working(self):
        """Switched out and both instruments turned to Line Clear by the signalmen."""
        return (self.switched_out() and self.commutator == LINE_CLEAR
                and self.remote_instr == LINE_CLEAR)

    def _sync_closed(self):
        if self.sw == SW_IN:
            self.closed_seen = False
        elif self.closed_working():
            self.closed_seen = True

    def _refuse(self, text, now, secs=6.0):
        self.refusal, self.refusal_until = text, now + secs
        self._note(text)
        return False

    def _press_key_out(self, now):
        if not self.i_switch:
            if self.sw == SW_PEER_CLOSING:            # agree: turn our key to OUT as well
                self._pulse("close_ack")
                self._bell("send", "CLOSE")
                self.sw = SW_OUT
                self._note("%s switched out: one-person working" % self.peer_name)
                return True
            return self._refuse("This box cannot be switched out", now)
        if self.sw == SW_OPENING:                     # changed mind: stay switched out
            self._pulse("open_cancel")
            self.sw = SW_OUT
            return True
        if self.sw != SW_IN:
            return False
        p = self.peer_name
        if not self.healthy:
            return self._refuse("No contact with %s: cannot switch out" % p, now)
        if self.obs != O_NONE:
            return self._refuse("Obstruction Danger in force: cannot switch out", now)
        if self.s_state != S_IDLE or self.r_state != R_IDLE or self.call != C_IDLE:
            return self._refuse("Finish all train movements before switching out", now)
        if self.commutator != NORMAL:
            return self._refuse("Turn your instrument to NORMAL before switching out", now)
        if self.remote_instr != NORMAL:
            return self._refuse("%s instrument must be at Normal to switch out" % p, now)
        self._pulse("close")
        self._bell("send", "CLOSE")
        self.sw = SW_CLOSING
        return True

    def _press_key_in(self, now):
        if not self.i_switch:
            if self.sw == SW_PEER_OPENING:            # agree: turn our key back to IN
                self._pulse("open_ack")
                self._bell("send", "OPEN")
                self.sw = SW_IN
                self._note("%s open: block working resumed" % self.peer_name)
                return True
            if self.sw == SW_OUT:
                return self._refuse("%s must turn its key to IN first" % self.peer_name, now)
            return False
        if self.sw == SW_CLOSING:                     # changed mind: stay open
            self._pulse("close_cancel")
            self.sw = SW_IN
            return True
        if self.sw != SW_OUT:
            return False
        p = self.peer_name
        if not self.healthy:
            return self._refuse("No contact with %s: cannot open the box" % p, now)
        if self.commutator != NORMAL:
            return self._refuse("Turn your instrument to NORMAL before opening", now)
        if self.remote_instr != NORMAL:
            return self._refuse("%s instrument must be at Normal to open" % p, now)
        self._pulse("open")
        self._bell("send", "OPEN")
        self.sw = SW_OPENING
        return True

    def _closed_hint(self):
        p = self.peer_name
        mine, theirs = self.commutator, self.remote_instr
        if mine == LINE_CLEAR and theirs == LINE_CLEAR:
            if self.i_switch:
                return "Closed working. To open: both instruments NORMAL, key IN"
            return "%s switched out: one-person working" % p
        if not self.closed_seen:                      # setting up closed working
            if mine != LINE_CLEAR:
                if mine == TRAIN_ON_LINE:
                    return "Switched out: verify line clear, NORMAL then LINE CLEAR"
                return "Switched out: verify line clear, turn instrument to LINE CLEAR"
            return "Waiting for %s to turn its instrument to LINE CLEAR" % p
        # closed working interrupted, or preparing to open
        if mine == LINE_CLEAR:
            return "Waiting for %s: LINE CLEAR to resume, NORMAL to open" % p
        if mine == TRAIN_ON_LINE:
            return "Line safe? Turn your instrument to NORMAL"
        if theirs != NORMAL:
            return "Waiting for %s instrument at NORMAL (or set LINE CLEAR)" % p
        if self.i_switch:
            return "Turn the key to IN to open, or LINE CLEAR to resume"
        return "Waiting for %s to open, or set LINE CLEAR to resume" % p

    def _publish_switch(self):
        self._pub("state/%s/switch" % self.box, SW_OUT if self.sw == SW_OUT else SW_IN, True)

    def _rx_close(self, line, now):
        if not self.i_switch and self.sw == SW_IN:
            self.sw = SW_PEER_CLOSING
            self._bell("recv", "CLOSE")

    def _rx_close_cancel(self, line, now):
        if self.sw == SW_PEER_CLOSING:
            self.sw = SW_IN

    def _rx_close_ack(self, line, now):
        if self.sw == SW_CLOSING:
            self.sw = SW_OUT
            self._publish_switch()
            self._bell("recv", "CLOSE")
            self._note("Switched out: one-person working")

    def _rx_open(self, line, now):
        if not self.i_switch and self.sw == SW_OUT:
            self.sw = SW_PEER_OPENING
            self._bell("recv", "OPEN")

    def _rx_open_cancel(self, line, now):
        if self.sw == SW_PEER_OPENING:
            self.sw = SW_OUT

    def _rx_open_ack(self, line, now):
        if self.sw == SW_OPENING:
            self.sw = SW_IN
            self._publish_switch()
            self._bell("recv", "OPEN")
            self._note("Box open: block working resumed")

    def _press_call(self, now):
        if self.call == C_IN:                       # acknowledge the peer's call
            self._pulse("call_ack")
            self._bell("send", "CA")
            self.call, self.call_since = C_ANSWERED, now
            return True
        if self.call == C_OUT:                      # unanswered: ring again, stay waiting
            self._pulse("call")
            self._bell("send", "CA")
            self.rang_again_at = now                # blink amber to confirm the press
            return True
        if self.call in (C_IDLE, C_READY, C_ANSWERED):
            self._pulse("call")                     # new call
            self._bell("send", "CA")
            self.call = C_OUT
            self.crossed_until = 0.0
            return True
        return False

    def _can_offer(self):
        return (self.call == C_READY and self.s_state == S_IDLE and self.obs == O_NONE
                and self.healthy)

    def _press_class(self, k, now):
        if k not in self.classes:
            return False
        if self._can_offer():
            self._pub("offer/%s/%s" % (self.box, self.send_line), str(k))
            self._bell("send", self._class_code(k))
            self.s_state, self.s_class, self.s_sent_at = S_OFFERED, k, now
            self.call = C_IDLE
            return True
        if self.s_state == S_OFFERED and self.s_class == k:   # second press withdraws
            self._pulse("withdraw", self.send_line)
            self.s_state = S_WITHDRAW
            return True
        return False

    def _press_accept(self, now):
        if self.r_state == R_OFFERED and self.obs == O_NONE and self.healthy:
            self._pulse("accept", self.recv_line)
            self._bell("send", self._class_code(self.r_class))   # acceptance repeats the code
            self.r_state = R_ACCEPTED
            return True
        return False

    def _press_tes(self, now):
        """Send TES on the sending line."""
        if self.s_state == S_ACCEPTED and self.authority():
            self._pulse("tes", self.send_line)
            self._bell("send", "TES")
            self.s_state = S_TES_SENT
            return True
        return False

    def _press_tes_ack(self, now):
        """Acknowledge TES on the receiving line."""
        if self.r_state == R_TES_IN:
            self._pulse("tes_ack", self.recv_line)
            self._bell("send", "TES")
            self.r_state = R_IN_SECTION
            return True
        return False

    def _press_tos(self, now):
        """Send TOS on the receiving line, after Call Attention has been answered."""
        if self.r_state == R_IN_SECTION and self.commutator == TRAIN_ON_LINE and self.call == C_READY:
            self._pulse("tos", self.recv_line)
            self._bell("send", "TOS")
            self.r_state = R_TOS_SENT
            self.call = C_IDLE
            return True
        return False

    def _press_tos_ack(self, now):
        """Acknowledge TOS on the sending line."""
        if self.s_state == S_TOS_IN:
            self._pulse("tos_ack", self.send_line)
            self._bell("send", "TOS")
            self.s_state, self.s_end = S_AWAIT_NORMAL, "tos"
            return True
        return False

    def _press_cancel(self, now):
        """Sending line: cancel before the train enters (after Call Attention answered),
        or clear a latched sending-line conflict once the block is safe."""
        if self.s_state == S_ACCEPTED and self.call == C_READY:
            self._pulse("cancel", self.send_line)
            self._bell("send", "CANCEL")
            self.s_state = S_CANCEL_SENT
            self.call = C_IDLE
            return True
        if self.s_state in (S_CONFLICT, S_FAULT) and self.remote_instr in (NORMAL, TRAIN_ON_LINE) \
                and self.remote_instr_fresh:
            self.s_state, self.s_class = S_IDLE, None
            self.fault_holds_route = False
            self._note("Sending line conflict/fault cleared by signalman")
            return True
        return False

    def _press_cancel_ack(self, now):
        """Receiving line: acknowledge a cancellation, or clear a latched receiving-line
        conflict once our instrument is Normal."""
        if self.r_state == R_CANCEL_IN:
            self._pulse("cancel_ack", self.recv_line)
            self._bell("send", "CANCEL")
            self.r_state, self.r_end = R_AWAIT_NORMAL, "cancel"
            if self.commutator == NORMAL:
                # Cancelled before Line Clear was given: the instrument is already
                # Normal, so finish now and republish Normal to release the sender.
                self.r_state, self.r_class = R_IDLE, None
                self._publish_instrument()
            return True
        if self.r_state in (R_CONFLICT, R_FAULT) and self.commutator == NORMAL:
            self.r_state, self.r_class = R_IDLE, None
            self._note("Receiving line conflict/fault cleared by signalman")
            return True
        return False

    def _press_obstruction(self, now):
        if self.obs == O_NONE:
            self._pub("sensor/obstruction", "ACTIVE", True)
            self._bell("send", "OBS")
            self.obs_raised_here = True
            self._enter_obstruction(O_IN_FORCE)
            return True
        if self.obs == O_UNACK:
            self._pulse("danger_ack")
            self.obs = O_IN_FORCE
            return True
        if self.obs == O_IN_FORCE and not self.my_clear and self.commutator == NORMAL:
            self._pulse("danger_clear")
            self.my_clear = True
            self._try_clear_obstruction()
            return True
        return False

    def selector(self, position, now):
        """Signalman moves the commutator (receiving line). Returns True if moved."""
        if position == self.commutator:
            return False
        ok = False
        if position == TRAIN_ON_LINE:
            ok = True                                  # always safe
        elif position == LINE_CLEAR:
            ok = (self.r_state == R_ACCEPTED and self.commutator == NORMAL
                  and self.obs == O_NONE and self.healthy)
            if self.sw == SW_OUT:                     # closed working: set by each signalman
                ok = self.commutator == NORMAL and self.obs == O_NONE
        elif position == NORMAL:
            # Restoring from Train On Line before any train has been
            # accepted into the section is also allowed (e.g. after restart).
            ok = (self.r_state in (R_IDLE, R_AWAIT_NORMAL, R_CONFLICT, R_FAULT)
                  or self.obs == O_IN_FORCE
                  or (self.r_state in (R_OFFERED, R_ACCEPTED) and self.commutator == TRAIN_ON_LINE))
        if not ok:
            self._note("Commutator move to %s refused in %s" % (position, self.r_state))
            return False
        self.commutator = position
        self.refusal = None                            # the signalman has acted on it
        self._publish_instrument()
        if position == NORMAL and self.r_state == R_AWAIT_NORMAL:
            self.r_state, self.r_class = R_IDLE, None
        return True

    # --------------------------------------------------------- network
    def receive(self, suffix, payload, retained, now):
        """A message on blockcom/<pair-id>/<suffix>."""
        parts = suffix.split("/")
        payload = (payload or "").strip()
        if parts[0] == "status" and len(parts) == 2 and parts[1] == self.peer:
            self.peer_status = payload
            if payload == "ONLINE" and not retained:
                self.peer_beat_at = now
            self._update_health(now)
            return
        if parts[0] == "heartbeat" and len(parts) == 2 and parts[1] == self.peer:
            self.peer_beat_at = now
            self._update_health(now)
            return
        if parts[0] == "state" and len(parts) == 4 and parts[1] == self.peer \
                and parts[2] == "instrument" and parts[3] == self.send_line:
            if payload in (NORMAL, LINE_CLEAR, TRAIN_ON_LINE):
                self.remote_instr = payload
                self.remote_instr_fresh = not retained
                if not retained and payload == NORMAL and self.s_state == S_AWAIT_NORMAL:
                    self.s_state, self.s_class = S_IDLE, None
            return
        if parts[0] == "state" and len(parts) == 3 and parts[1] == self.sw_box and parts[2] == "switch":
            if payload == SW_OUT and self.sw in (SW_IN, SW_PEER_CLOSING, SW_CLOSING):
                self.sw = SW_OUT
                self._note("%s is switched out" % ("This box" if self.i_switch else self.peer_name))
            elif payload == SW_IN and self.sw in (SW_OUT, SW_OPENING, SW_PEER_OPENING):
                self.sw = SW_IN
            return
        if parts[:2] == ["sensor", "obstruction"]:
            self._rx_obstruction(payload, retained, now)
            return
        if retained:
            return                                   # events are never acted on from retained copies
        if parts[0] == "offer" and len(parts) == 3 and parts[1] == self.peer and parts[2] == self.recv_line:
            self._rx_offer(payload, now)
            return
        if parts[0] != "sensor" or len(parts) < 3 or parts[1] != self.peer or payload != "ACTIVE":
            return                                   # D3: act on ACTIVE only
        action = parts[2]
        line = parts[3] if len(parts) > 3 else None
        handler = getattr(self, "_rx_" + action, None)
        if handler:
            handler(line, now)

    def _rx_call(self, line, now):
        if self.call == C_OUT:                       # crossed calls: both abandon
            self.call = C_IDLE
            self.crossed_until = now + self.crossed_flash_s
            self._bell("recv", "CA")
            self._note("Crossed Call Attention: call again")
            return
        self.call = C_IN
        self._bell("recv", "CA")

    def _rx_call_ack(self, line, now):
        if self.call == C_OUT:
            self.call, self.call_since = C_READY, now
            self._bell("recv", "CA")

    def _rx_offer(self, payload, now):
        try:
            k = int(payload)
        except ValueError:
            return
        if k not in self.classes or self.obs != O_NONE:
            return
        if self.r_state == R_IDLE and self.call == C_ANSWERED:
            self.r_state, self.r_class = R_OFFERED, k
            self.call = C_IDLE
            self._bell("recv", self._class_code(k))

    def _rx_withdraw(self, line, now):
        if line != self.recv_line:
            return
        if self.r_state == R_OFFERED:
            self._pulse("withdraw_ack", self.recv_line)
            self.r_state, self.r_class = R_IDLE, None
        elif self.r_state == R_ACCEPTED:
            self.r_state = R_CONFLICT                  # crossed accept / withdraw
            self._note("Accept and withdraw crossed: conflict on %s line" % self.recv_line)

    def _rx_withdraw_ack(self, line, now):
        if line == self.send_line and self.s_state == S_WITHDRAW:
            self.s_state, self.s_class = S_IDLE, None

    def _rx_accept(self, line, now):
        if line != self.send_line:
            return
        if self.s_state == S_OFFERED:
            self.s_state = S_ACCEPTED
            self._bell("recv", self._class_code(self.s_class))
        elif self.s_state == S_WITHDRAW:
            self.s_state = S_CONFLICT
            self._note("Accept and withdraw crossed: conflict on %s line" % self.send_line)

    def _rx_tes(self, line, now):
        if line == self.recv_line and self.r_state == R_ACCEPTED:
            self.r_state = R_TES_IN
            self._bell("recv", "TES")

    def _rx_tes_ack(self, line, now):
        if line == self.send_line and self.s_state == S_TES_SENT:
            self.s_state = S_IN_SECTION
            self._bell("recv", "TES")

    def _rx_tos(self, line, now):
        if line == self.send_line and self.s_state in (S_TES_SENT, S_IN_SECTION):
            if self.call == C_ANSWERED:
                self.call = C_IDLE                     # the Call Attention we answered was for this
            self.s_state = S_TOS_IN
            self._bell("recv", "TOS")

    def _rx_tos_ack(self, line, now):
        if line == self.recv_line and self.r_state == R_TOS_SENT:
            self.r_state, self.r_end = R_AWAIT_NORMAL, "tos"
            self._bell("recv", "TOS")

    def _rx_cancel(self, line, now):
        if line == self.recv_line and self.r_state == R_ACCEPTED:
            if self.call == C_ANSWERED:
                self.call = C_IDLE
            self.r_state = R_CANCEL_IN
            self._bell("recv", "CANCEL")

    def _rx_cancel_ack(self, line, now):
        if line == self.send_line and self.s_state == S_CANCEL_SENT:
            self.s_state, self.s_end = S_AWAIT_NORMAL, "cancel"
            self._bell("recv", "CANCEL")

    def _rx_danger_ack(self, line, now):
        self._note("%s acknowledged Obstruction Danger" % self.peer_name)

    def _rx_danger_clear(self, line, now):
        if self.obs != O_NONE:
            self.peer_clear = True
            self._try_clear_obstruction()

    # ------------------------------------------------------ obstruction
    def _enter_obstruction(self, state):
        self.obs = state
        self.my_clear = self.peer_clear = False
        self.call = C_IDLE
        # All offers and authority are void. Nothing is reinstated later.
        self.s_state, self.s_class = S_IDLE, None
        self.fault_holds_route = False
        self.r_state, self.r_class = R_IDLE, None
        if self.commutator != TRAIN_ON_LINE:
            self.commutator = TRAIN_ON_LINE
            self._publish_instrument()
        self._note("Obstruction Danger in force")

    def _rx_obstruction(self, payload, retained, now):
        if payload == "ACTIVE" and self.obs == O_NONE:
            self.obs_raised_here = False
            self._enter_obstruction(O_UNACK)
            self._bell("recv", "OBS")
        elif payload == "INACTIVE" and self.obs != O_NONE and not retained:
            self.obs, self.obs_raised_here = O_NONE, False
            self.my_clear = self.peer_clear = False
            self._note("Obstruction Danger cleared")

    def _try_clear_obstruction(self):
        if self.my_clear and self.peer_clear:
            self._pub("sensor/obstruction", "INACTIVE", True)
            self.obs, self.obs_raised_here = O_NONE, False
            self.my_clear = self.peer_clear = False
            self._note("Obstruction Danger cleared")

    # --------------------------------------------------------- outputs
    def authority(self):
        """Movement authority on the sending line, for the NX adapter. While the
        switching box is closed, both boxes run their sending line freely; route
        limits for closed working (e.g. CMR to CRS-24 only) belong to the NX logic,
        which reads the switched-out flag.

        Granted at acceptance with a fresh Line Clear, then held through TES and
        Train On Line until TOS is received: there are no track detectors, so the
        route must stay set while the train is in section. Obstruction Danger,
        Cancel Train remove it. Loss of contact before TES removes it; loss of
        contact after TES keeps it until the signalmen clear the fault."""
        if self.switched_out():
            return self.obs == O_NONE and self.closed_working()
        if self.obs != O_NONE:
            return False
        if self.s_state in (S_TES_SENT, S_IN_SECTION):
            return True
        if self.s_state == S_FAULT and self.fault_holds_route:
            return True                     # contact lost with the train in section
        return (self.s_state == S_ACCEPTED and self.remote_instr == LINE_CLEAR
                and self.remote_instr_fresh and self.healthy)

    def view(self, now):
        """Desired presentation. Flashing is the adapter's job."""
        self._sync_closed()
        lamps = dict((b, OFF) for b in BUTTONS)

        # Call Attention
        if self.crossed_until and now < self.crossed_until:
            lamps["call"] = FLASH_WHITE
        elif self.call == C_OUT:
            lamps["call"] = AMBER
            if self.rang_again_at is not None:      # re-press: amber blinks off and on
                phase = int((now - self.rang_again_at) / self.repress_blink_s)
                if 0 <= phase < 2 * self.repress_blinks - 1 and phase % 2 == 0:
                    lamps["call"] = OFF
        elif self.call == C_IN:
            lamps["call"] = FLASH_AMBER
        elif self.call in (C_READY, C_ANSWERED):
            lamps["call"] = OFF                     # answered: guidance moves to the next button
        elif self.obs == O_NONE and self.healthy and (
                (self.s_state == S_IDLE and self.r_state == R_IDLE)            # start a train
                or (self.r_state == R_IN_SECTION and self.commutator == TRAIN_ON_LINE)):  # before TOS
            lamps["call"] = WHITE

        # Class buttons: sending only (not while our Call Attention was for TOS)
        tos_due = self.r_state == R_IN_SECTION and self.commutator == TRAIN_ON_LINE
        if self._can_offer() and not tos_due:
            for k in self.classes:
                lamps["class%d" % k] = WHITE
        elif self.s_class is not None:
            k = "class%d" % self.s_class
            if self.s_state in (S_OFFERED, S_WITHDRAW):
                lamps[k] = AMBER
            elif self.s_state in (S_CONFLICT, S_FAULT):
                lamps[k] = RED
            elif self.s_state != S_IDLE:
                lamps[k] = GREEN

        # Accept
        if self.r_state == R_OFFERED:
            lamps["accept"] = WHITE
        elif self.r_state in (R_CONFLICT, R_FAULT):
            lamps["accept"] = RED
        elif self.r_state != R_IDLE:
            lamps["accept"] = GREEN

        # Receiving class buttons: show the class offered; press the lit one to accept
        if self.r_class is not None and self.r_state != R_IDLE:
            k = "rxclass%d" % self.r_class
            if self.r_state == R_OFFERED:
                lamps[k] = FLASH_AMBER
            elif self.r_state in (R_CONFLICT, R_FAULT):
                lamps[k] = RED
            else:
                lamps[k] = GREEN

        # Train movement buttons: flashing amber = incoming, answer it; steady amber =
        # exchange under way (sent, or acknowledged but the instrument not yet moved);
        # white = next step. Green is kept for an accepted train.
        # Sending side: TES (send), ACKNOWLEDGE TRAIN OUT, CANCEL TRAIN
        t = OFF
        if self.s_state == S_ACCEPTED and self.authority():
            t = WHITE
        elif self.s_state == S_TES_SENT:
            t = AMBER
        elif self.s_state == S_IN_SECTION and self.remote_instr != TRAIN_ON_LINE:
            t = AMBER                               # exchange not complete until the section shows Train On Line
        lamps["tes"] = t
        t = OFF
        if self.s_state == S_TOS_IN:
            t = FLASH_AMBER
        elif self.s_state == S_AWAIT_NORMAL and self.s_end == "tos":
            t = AMBER                               # acknowledged: instrument still to move
        lamps["tos_ack"] = t
        t = OFF
        if self.s_state in (S_CONFLICT, S_FAULT):
            t = RED
        elif self.s_state == S_CANCEL_SENT:
            t = AMBER
        elif self.s_state == S_AWAIT_NORMAL and self.s_end == "cancel":
            t = AMBER                               # acknowledged: instrument still to move
        elif self.s_state == S_ACCEPTED and self.call == C_READY:
            t = WHITE                               # Call Attention answered: Cancel available
        lamps["cancel"] = t

        # Receiving side: ACKNOWLEDGE TRAIN ENTERING, TOS (send), ACKNOWLEDGE CANCEL
        t = OFF
        if self.r_state == R_TES_IN:
            t = FLASH_AMBER
        elif self.r_state == R_IN_SECTION and self.commutator != TRAIN_ON_LINE:
            t = AMBER                               # acknowledged: instrument still to move
        lamps["tes_ack"] = t
        t = OFF
        if tos_due and self.call == C_READY:
            t = WHITE
        elif self.r_state == R_TOS_SENT:
            t = AMBER
        elif self.r_state == R_AWAIT_NORMAL and self.r_end == "tos":
            t = AMBER                               # acknowledged: instrument still to move
        lamps["tos"] = t
        t = OFF
        if self.r_state in (R_CONFLICT, R_FAULT):
            t = RED
        elif self.r_state == R_CANCEL_IN:
            t = FLASH_AMBER
        elif self.r_state == R_AWAIT_NORMAL and self.r_end == "cancel":
            t = AMBER                               # acknowledged: instrument still to move
        lamps["cancel_ack"] = t

        # Obstruction
        if self.obs == O_UNACK:
            lamps["obstruction"] = FLASH_RED
        elif self.obs == O_IN_FORCE:
            if self.my_clear:
                lamps["obstruction"] = AMBER        # our confirmation sent, waiting for the peer
            elif self.commutator == NORMAL:
                lamps["obstruction"] = WHITE        # next step: press to confirm the line is clear
            else:
                lamps["obstruction"] = RED          # set the instrument to Normal first

        # Switch-out: comms inhibited. Both boxes use their box switch: the closing
        # box turns its key first, the other box agrees by turning its own key.
        if self.sw != SW_IN:
            for b in lamps:
                if b != "obstruction":
                    lamps[b] = OFF
        if self.i_switch:
            key = SW_OUT if self.sw in (SW_CLOSING, SW_OUT) else SW_IN
            box_lamp = {SW_CLOSING: AMBER, SW_OPENING: AMBER, SW_OUT: RED}.get(self.sw, OFF)
            if self.sw == SW_OUT and not self.closed_working():
                box_lamp = FLASH_AMBER              # instruments not both at Line Clear
        else:
            key = SW_OUT if self.switched_out() else SW_IN
            box_lamp = {SW_PEER_CLOSING: FLASH_AMBER, SW_PEER_OPENING: FLASH_AMBER,
                        SW_OUT: RED}.get(self.sw, OFF)
            if self.sw == SW_OUT and not self.closed_working():
                box_lamp = FLASH_AMBER

        reminder = self.commutator != NORMAL and (
            self.r_state in (R_AWAIT_NORMAL, R_CONFLICT, R_FAULT) or self.obs == O_IN_FORCE)

        dials = {self.recv_line: self.commutator, self.send_line: self.remote_instr}

        return {
            "lamps": lamps,
            "reminder": reminder,
            "dials": dials,
            "selector": self.commutator,
            "display": self._display_text(),
            "hint": self.hint(now),
            "authority": {self.send_line: self.authority(), self.recv_line: False},
            "box_switch": key,
            "box_lamp": box_lamp,
            "switched_out": self.switched_out(),
            "closed_working": self.closed_working() and self.obs == O_NONE,
        }

    def hint(self, now):
        """One-line guidance for the signalman: what to do next, or what we are waiting for.
        Kept short enough for a single line on the panel's hints window."""
        p = self.peer_name
        if not self.connected:
            return "Not connected to the broker"
        if self.refusal and now < self.refusal_until:
            return self.refusal
        if self.obs == O_NONE or self.sw != SW_IN:
            n = self.sw_name
            if self.sw == SW_PEER_CLOSING:
                return "%s wants to switch out: turn your key to OUT to agree" % p
            if self.sw == SW_PEER_OPENING:
                return "%s wants to open: turn your key to IN to agree" % p
            if self.sw == SW_CLOSING:
                return "Switching out: waiting for %s to agree" % p
            if self.sw == SW_OPENING:
                return "Opening: waiting for %s to agree" % p
            if self.sw == SW_OUT and self.obs == O_NONE:
                return self._closed_hint()
        if not self.healthy:
            return "No contact with %s: check %s is running" % (p, p)
        if self.obs == O_UNACK:
            return "Obstruction Danger: press OBSTRUCTION DANGER to acknowledge"
        if self.obs == O_IN_FORCE:
            if self.my_clear:
                return "Waiting for %s to confirm the line is clear" % p
            if self.commutator != NORMAL:
                return "When the line is safe, turn your instrument to NORMAL"
            return "Line safe? Press OBSTRUCTION DANGER to confirm it is clear"
        if self.s_state in (S_CONFLICT, S_FAULT):
            return "Telephone %s to agree the block, then press CANCEL TRAIN" % p
        if self.r_state in (R_CONFLICT, R_FAULT):
            return "Telephone %s, agree the block, then press ACK CANCEL" % p
        if self.crossed_until and now < self.crossed_until:
            return "Calls crossed: press CALL ATTENTION again"
        # something received that needs our reply
        if self.call == C_IN:
            return "%s is calling: press CALL ATTENTION to answer" % p
        if self.r_state == R_TES_IN:
            return "Train entering section: press ACK TRAIN ENTERING"
        if self.s_state == S_TOS_IN:
            return "Train out of section: press ACK TRAIN OUT"
        if self.r_state == R_CANCEL_IN:
            return "%s cancelled the train: press ACK CANCEL" % p
        if self.r_state == R_OFFERED:
            return "Class %d Offered: verify line clear - press flashing class button" % self.r_class
        # our own next step
        if self.r_state == R_AWAIT_NORMAL:
            return "Turn your instrument to NORMAL"
        if self.r_state == R_ACCEPTED:
            if self.commutator == TRAIN_ON_LINE:
                return "Verify the line is clear, then NORMAL and LINE CLEAR"
            if self.commutator == NORMAL:
                return "Verify the line is clear, then turn to LINE CLEAR"
        if self.r_state == R_IN_SECTION:
            if self.commutator != TRAIN_ON_LINE:
                return "Turn your instrument to TRAIN ON LINE"
            if self.call == C_READY:
                return "Press TRAIN OUT OF SECTION"
            if self.call == C_IDLE:
                return "Tail lamp seen, train complete? Press CALL ATTENTION"
        if self.s_state == S_ACCEPTED and self.authority():
            return "Line clear: press TRAIN ENTERING SECTION as the train goes"
        if self.call == C_READY and self.s_state == S_IDLE:
            return "%s answered: press the class of train to offer" % p
        # waiting for the other box
        if self.call == C_OUT:
            return "Calling %s: press CALL ATTENTION again to ring again" % p
        if self.s_state == S_OFFERED:
            return "Waiting for %s to accept (press the class again to withdraw)" % p
        if self.s_state == S_WITHDRAW:
            return "Withdrawing the offer: waiting for %s" % p
        if self.s_state == S_ACCEPTED:
            return "Accepted: waiting for %s to give Line Clear" % p
        if self.s_state == S_TES_SENT:
            return "Waiting for %s to acknowledge Train Entering Section" % p
        if self.s_state == S_IN_SECTION:
            return "Train in section: waiting for Train Out of Section"
        if self.s_state == S_AWAIT_NORMAL:
            return "Waiting for %s to set their instrument to Normal" % p
        if self.s_state == S_CANCEL_SENT:
            return "Cancelling: waiting for %s to acknowledge" % p
        if self.r_state == R_ACCEPTED:
            return "Line Clear given: waiting for Train Entering Section"
        if self.r_state == R_TOS_SENT:
            return "Waiting for %s to acknowledge Train Out of Section" % p
        if self.call == C_ANSWERED:
            return "Answered: waiting for %s" % p
        if self.commutator != NORMAL:
            return "Turn your instrument to NORMAL"
        return "Press CALL ATTENTION to offer a train to %s" % p

    def _display_text(self):
        if self.switched_out():
            return "%s SWITCHED OUT" % ("THIS BOX" if self.i_switch else self.peer_name)
        if self.obs == O_UNACK:
            return "OBSTRUCTION DANGER\nACKNOWLEDGE"
        if self.obs == O_IN_FORCE:
            if self.my_clear:
                return "OBSTRUCTION DANGER\nWAITING FOR %s TO CONFIRM" % self.peer_name
            if self.commutator != NORMAL:
                return "OBSTRUCTION DANGER\nSET INSTRUMENT TO NORMAL"
            if self.peer_clear:
                return "%s CONFIRMED CLEAR\nPRESS TO CONFIRM CLEAR" % self.peer_name
            return "OBSTRUCTION DANGER\nPRESS TO CONFIRM CLEAR"
        if not self.healthy:
            return "NO CONTACT WITH %s" % self.peer_name
        if self.r_state in (R_CONFLICT, R_FAULT) or self.s_state in (S_CONFLICT, S_FAULT):
            return "CHECK BLOCK - CALL %s" % self.peer_name
        if self.r_class is not None:
            name = self.classes.get(self.r_class, ("", None))[0]
            status = {R_OFFERED: "OFFERED", R_ACCEPTED: "ACCEPTED", R_TES_IN: "ENTERING",
                      R_IN_SECTION: "IN SECTION", R_TOS_SENT: "OUT OF SECTION",
                      R_AWAIT_NORMAL: "SET TO NORMAL", R_CANCEL_IN: "CANCELLED"}.get(self.r_state, "")
            return "CLASS %d %s  %s" % (self.r_class, name, status)
        return ""

    def drain(self):
        """Return and clear (outbox, bells, log)."""
        out, bells, log = self.outbox, self.bells, self.log
        self.outbox, self.bells, self.log = [], [], []
        return out, bells, log
