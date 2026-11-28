import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import boxcom_core as bc, boxcom_sim as bs

def run_until(sim, t, cond, limit=60):
    while not cond() and t < limit:
        t = round(t + 0.1, 3); sim.tick(t)
    assert cond(), "condition not reached"
    return t

def fb(sim, kind, arg, t):
    n = sim.wrong
    (sim.press if kind == "p" else sim.selector)(arg, t)
    assert sim.wrong == n + 1, ("no feedback for", arg)
    return sim.feedback

cases = []
s = bs.Sim("A", "send", seed=1); t = 0.1; s.tick(t)
cases.append(("class before Call Attention", fb(s, "p", "class%d" % s.user_target, t)))
cases.append(("TES with nothing accepted", fb(s, "p", "tes", t + 2)))
cases.append(("Line Clear with nothing offered", fb(s, "s", bc.LINE_CLEAR, t + 3)))
cases.append(("Obstruction with none reported", fb(s, "p", "obstruction", t + 4)))
s.press("call", 6); t = run_until(s, 6, lambda: s.user.call == bc.C_READY)
wrong = (s.user_target + 1) % 6
cases.append(("wrong class", fb(s, "p", "class%d" % wrong, t)))
s.press("class%d" % s.user_target, t + 1.2)
cases.append(("TES before acceptance", fb(s, "p", "tes", t + 2.5)))
t = run_until(s, t + 2.5, lambda: s.user.s_state == bc.S_ACCEPTED)
cases.append(("TES before Line Clear", fb(s, "p", "tes", t)))
cases.append(("Cancel without Call Attention", fb(s, "p", "cancel", t + 1.2)))
t = run_until(s, t + 1.2, lambda: s.user.authority())
s.press("tes", t)
cases.append(("Cancel after TES", fb(s, "p", "cancel", t + 1.2)))

r = bs.Sim("B", "receive", seed=2); t = 0.0
t = run_until(r, t, lambda: r.user.call == bc.C_IN)
cases.append(("offering in a receive exercise", fb(r, "p", "class2", t)))
r.press("call", t + 0.1)
t = run_until(r, t, lambda: r.user.r_state == bc.R_OFFERED)
cases.append(("Line Clear before accepting", fb(r, "s", bc.LINE_CLEAR, t)))
cases.append(("wrong received class", fb(r, "p", "rxclass%d" % ((r.user.r_class + 1) % 6), t + 0.1)))
r.press("rxclass%d" % r.user.r_class, t + 1.3); r.selector(bc.LINE_CLEAR, t + 1.4)
t = run_until(r, t + 1.4, lambda: r.user.r_state == bc.R_TES_IN)
cases.append(("Normal after Line Clear given", fb(r, "s", bc.NORMAL, t)))
r.press("tes_ack", t + 0.1)
cases.append(("TOS before Train On Line", fb(r, "p", "tos", t + 1.3)))
r.selector(bc.TRAIN_ON_LINE, t + 1.4)
cases.append(("TOS before the train has cleared", fb(r, "p", "tos", t + 2.6)))
cases.append(("Call Attention while the train is still in section", fb(r, "p", "call", t + 3)))
for name, text in cases:
    print("%-48s %s" % (name, text))
