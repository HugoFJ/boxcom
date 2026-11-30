# BoxCom block working simulator

A training simulator for BoxCom, the British-style block communications system used between Shed End (Box A) and Cornwall Road Station (Box B, CRS) on the Cornwall Marsh Railway.

You choose a box and an exercise. The page shows that box's block instrument, block communications panel and signal box switch, and a simulated signalman works the other box. Guidance is always on, as on the real panel: a white lamp and the message at the foot of the panel show the next step. A press that is not allowed is refused with an explanation of why.

## Exercises

| Exercise | What happens |
|---|---|
| Send a train | Offer a train of a randomly chosen class, send it through the section and close the block. |
| Receive a train | The other box offers you a train. Accept it, give Line Clear, then clear the block once it has passed complete. |
| Trains both ways | You send a train while the other box sends you one. The sequences overlap, and Call Attention can cross. |
| Cancel a train you have offered | Your train is accepted, then fails. Cancel it. |
| Receive a cancellation | You accept a train and give Line Clear, then the other box cancels it. |
| Send Obstruction Danger | A train is on its way to you when an obstruction is reported. Send Obstruction Danger, then clear it once the line is safe. |
| Receive Obstruction Danger | While you are sending a train, the other box sends Obstruction Danger. |
| Close and reopen CRS | Switch CRS out for one-person working, then open it again. Closing always starts at CRS. |

Every exercise can be run from either box.

## Buttons or bell codes

Each step can be done with the panel buttons or by tapping the bell code on the instrument's tapper (the space bar on a keyboard). The guidance shows the code for each step, for example "Press CALL ATTENTION to offer your Class 2 train · bell 1".

A tapped code is read in context, as a signalman hears it. 2 is Train Entering Section when you are sending, or its acknowledgement when one has just arrived. A class code offers your train, or accepts the train offered to you when you repeat its code. The panel shows the code as you tap it, and the coach confirms what was heard ("Heard 3-1: Class 1 Passenger"). An unknown code, or one that makes no sense at that stage, is refused with an explanation.

The gap between groups is judged from your own beat, so fast and slow tappers are both read correctly.

| Code | Meaning |
|---|---|
| 1 | Call Attention, or answering it |
| 2-3, 3-1, 1-3, 3-2, 3, 2-2-1 | Class 0 to Class 5: offering, or accepting by repeating |
| 2 | Train Entering Section, or acknowledging it |
| 2-1 | Train Out of Section, or acknowledging it |
| 3-5 | Cancelling, or acknowledging it |
| 6 | Obstruction Danger: raising, acknowledging, or confirming the line is clear |
| 5-5-7, 5-5-5 | Closing and opening the signal box |

## Tablets and phones

The panel scales to fit the screen, and re-fits when the device is rotated. On tablets and computers the whole panel fits without scrolling. On a phone it fits the width and scrolls, because fitting the height would make it too small to use; landscape works best.

- **Full screen** in the top bar hides the browser's bars where the browser allows it (computers, Android, iPad; not iPhone).
- **Add to Home Screen** (Safari's share menu, or the browser menu on Android) gives the simulator its own icon, and it then opens full screen with no browser bars, on iPhone too.

## How it works

The page runs Python in the browser with [Pyodide](https://pyodide.org), bundled in `pyodide/`, so nothing is fetched from other servers.

- `boxcom_core.py` is the BoxCom state machine, **unchanged** from the JMRI script (`Dropbox/jython/boxcom/`). The simulator follows the same rules as the real panels.
- `boxcom_sim.py` runs two cores, the trainee's and the simulated signalman's, with a message bus between them. It also simulates the trains, runs the exercises and writes the feedback.
- `sim.js`, `sim.css` and `index.html` draw the panel from the BoxCom artwork in `art/` and play the bell codes in `sounds/`.

No broker, server or account is needed. Everything runs in the visitor's browser.

## Publishing on GitHub Pages

1. Create a **public** repository, for example `boxcom-simulator`.
2. Upload the **contents** of this folder to the repository root, including `.nojekyll`.
3. In the repository, open **Settings › Pages**. Under **Build and deployment**, choose **Deploy from a branch**, branch `main`, folder `/ (root)`, and **Save**.
4. After a minute or two the address appears on that page: `https://<username>.github.io/boxcom-simulator/`.

## Running it locally

Browsers will not load the Python and sound files from a page opened straight from disk. On Windows, double-click `Run simulator locally.bat`. Otherwise, serve the folder:

```
python -m http.server 8000
```

Then open <http://localhost:8000>.

## Keeping it in step with the railway

After any change, raise the version number in `index.html` (`BOXCOM_VERSION` and the two `?v=` links). Browsers then fetch the new files at once, instead of reusing cached copies for up to 10 minutes.

When `boxcom_core.py` changes, copy the new file over the one here and run the tests:

```
python tests/test_sim.py        # every exercise, both boxes, following only the guidance
python tests/test_feedback.py   # the explanation given for a selection of wrong moves
python tests/test_tapper.py     # bell code decoding at different tapping speeds
```

`test_sim.py` plays each exercise from both boxes with six random seeds, doing only what the guidance says, once with the buttons and once tapping every bell code. It checks three things: following the guidance never produces a refusal, the button the guidance names is always lit, and every exercise finishes.

## Licence

BoxCom and this simulator: GPL v2 (see `LICENSE`). Pyodide is distributed under the Mozilla Public License 2.0. The bell recordings and panel artwork were made for the Cornwall Marsh Railway.
