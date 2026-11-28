# Plays every scenario from both boxes, doing only what the guidance says.
import os, re, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import boxcom_core as bc
import boxcom_sim as bs

def act(sim, now):
    h, kind = sim.hint(now)
    if kind != "hint":
        return None
    H, u = h.upper(), sim.user
    if H.startswith(("WAIT", "CLOSED WORKING: WAIT")) or ("WAIT" in H and "PRESS" not in H and "TURN" not in H):
        return None
    if "AGAIN TO RING" in H:
        return None
    m = re.search(r"PRESS CLASS (\d)", H)
    if m: return ("press", "class" + m.group(1))
    if "FLASHING CLASS" in H: return ("press", "rxclass%d" % u.r_class)
    for text, b in (("ACK TRAIN ENTERING", "tes_ack"), ("ACK TRAIN OUT", "tos_ack"), ("ACK CANCEL", "ack_cancel"),
                    ("PRESS TRAIN ENTERING SECTION", "tes"), ("PRESS TRAIN OUT OF SECTION", "tos"),
                    ("PRESS CANCEL TRAIN", "cancel"), ("PRESS OBSTRUCTION DANGER", "obstruction"),
                    ("CONFIRM WITH OBSTRUCTION DANGER", "obstruction"),
                    ("PRESS CALL ATTENTION", "call"), ("KEY TO OUT", "key_out"), ("KEY TO IN", "key_in"),
                    ("KEY IN", "key_in")):
        if text in H:
            return ("press", "cancel_ack" if b == "ack_cancel" else b)
    if "NORMAL THEN LINE CLEAR" in H or "NORMAL AND LINE CLEAR" in H:
        return ("sel", bc.NORMAL if u.commutator == bc.TRAIN_ON_LINE else bc.LINE_CLEAR)
    if "LINE CLEAR" in H and "TURN" in H: return ("sel", bc.LINE_CLEAR)
    if "TRAIN ON LINE" in H and "TURN" in H: return ("sel", bc.TRAIN_ON_LINE)
    if "NORMAL" in H and "TURN" in H: return ("sel", bc.NORMAL)
    if "PRESS" not in H and "TURN" not in H:
        return None                                  # a "wait" hint
    raise AssertionError("trainee cannot act on hint: %r" % h)

def beats(code, t0, beat=0.22, gap=0.7):
    """Beat times for a code tapped at a human pace, e.g. '3-1'."""
    out, t = [], t0
    for g, n in enumerate(code.split("-")):
        if g:
            t += gap - beat
        for i in range(int(n)):
            out.append(round(t, 3)); t += beat
    return out

def run(box, scen, seed, tapping=False):
    t = 0.0
    sim = bs.Sim(box, scen, now=t, seed=seed)
    next_act, last = 0.0, None
    trace = []
    while t < 900:
        t = round(t + 0.1, 3)
        sim.tick(t)
        if sim.complete_at is not None:
            return sim, t, trace
        if t >= next_act:
            a = act(sim, t)
            if a:
                trace.append((t, a, sim.hint(t)[0]))
                if a[0] == "press" and a[1] not in ("key_in", "key_out"):
                    lamp = sim.frame(t)["lamps"].get(a[1])
                    assert lamp not in (None, bc.OFF), ("unlit button", box, scen, seed, a, sim.hint(t))
                code = sim._code(a[1]) if a[0] == "press" and tapping and not a[1].startswith("key") else None
                if code:
                    times = beats(code, t)
                    for bt in times:                     # tap the code, ticking the clock between beats
                        while t < bt:
                            t = round(t + 0.02, 3); sim.tick(t)
                        sim.press("tap", t)
                    end = t + 1.3
                    while t < end:
                        t = round(t + 0.02, 3); sim.tick(t)
                    assert sim.wrong == 0, (box, scen, seed, "tapped", code, a, sim.coach, trace[-6:])
                else:
                    (sim.press if a[0] == "press" else sim.selector)(a[1], t)
                    assert sim.wrong == 0, (box, scen, seed, a, sim.coach, trace[-6:])
                next_act = t + 1.5
    raise AssertionError("did not complete: %s %s seed %s; hint %r; trace %s" % (box, scen, seed, sim.hint(t), trace[-8:]))

if __name__ == "__main__":
    n = 0
    for tapping in (False, True):
        for scen in bs.SCENARIO_IDS:
            for box in ("A", "B"):
                for seed in range(6):
                    sim, t, trace = run(box, scen, seed, tapping)
                    n += 1
                print("ok %-8s %-12s box %s  %4.0f s, %d actions" % (
                    "tapping" if tapping else "buttons", scen, box, t, len(trace)))
    print("%d runs passed" % n)
