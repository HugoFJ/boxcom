# Tapper decoding at different speeds, and what wrong codes produce.
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import boxcom_core as bc, boxcom_sim as bs
from test_sim import beats

codes = ["1", "2", "3", "6", "2-1", "3-1", "1-3", "2-3", "3-2", "3-5", "2-2-1", "5-5-7"]
speeds = {"fast": (0.14, 0.45), "normal": (0.22, 0.7), "slow": (0.35, 1.0)}
s = bs.Sim("A", "send", seed=0)
bad = 0
for name, (beat, gap) in speeds.items():
    for c in codes:
        got = bc.BoxCore.decode_taps(beats(c, 0.0, beat, gap), s.tap_gap(beats(c, 0.0, beat, gap)))
        if got != c:
            bad += 1; print("MISREAD", name, c, "->", got)
print("decoder: %d codes x %d speeds, %d misread" % (len(codes), len(speeds), bad))

def tap(sim, code, t):
    for bt in beats(code, t):
        sim.tick(bt); sim.press("tap", bt)
    t = bt
    end = t + 1.5
    while t < end:
        t = round(t + 0.05, 3); sim.tick(t)
    return t

for code in ("4-1", "2-1", "2", "3-5", "6"):
    sim = bs.Sim("A", "send", seed=0); t = tap(sim, code, 1.0)
    print("%-4s idle, sending exercise -> %s" % (code, sim.feedback))
sim = bs.Sim("A", "send", seed=0); t = tap(sim, "1", 1.0)
while sim.user.call != bc.C_READY:
    t = round(t + 0.1, 3); sim.tick(t)
wrong = "3-1" if sim.user_target != 1 else "3"
t = tap(sim, wrong, t)
print("%-4s wrong class -> %s" % (wrong, sim.feedback))
