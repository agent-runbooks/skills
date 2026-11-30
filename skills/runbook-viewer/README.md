# runbook-viewer

Shows where a [runbook](../agent-runbook-authoring) run is and what its steps wrote, on a page on localhost, so you don't have to dig through the run directory.

The viewer reads runs of engine 1.x and 2.x.

## The page

The header names the run, its runbook and its status, and on the right the run's clock, which ticks while a step is open.

On the left is the run as a route, the same tree as `flow.py <run> status` prints: a line down the column with a station per step. The line is coloured down to the last step that started and pale after it. A run that goes on ends in a dashed tail, a run that ended in its last station. The station says how the step went:

- a ring: done
- a pale ring: not started yet
- a ring with an arc going round its dot: running
- an amber `?`: waiting for an answer
- a red disc: failed, interrupted or cancelled (`✗`), or blocked (`!`)

A parallel or a foreach is a diamond on the line, with its name and a count of its branches or items by status. Each branch or item hangs off the line on a stub, as one row with the step it is on now or the one it ended with, and a group inside it hangs off a line of its own. A row names its executor and its duration, and its note, as `findings: 2`, under it. `review#2` is the second run of `review`, and `fix@2` is `fix` started again after it was interrupted.

Above the steps is a row of chips: "Inputs", the run's inputs as a table, then the run's own files: `brief.md`, `progress.md`, the diff, and the item list of each foreach. Click a row or a chip to see it on the right. A row shows everything that happened in it: every attempt with its status, executor, duration and lines from `progress.md`, and the files it wrote, a code step's log among them, markdown rendered, diffs coloured. For a step that was to continue or fork the session of an earlier one, the attempt names that session. A step waiting for an answer shows the question.

The page refreshes every two seconds and follows the run, jumping to the running step or to the question waiting for an answer, with "Live" in the header. Clicking a row or a chip stops that, and "Back to live step", or "Back to last step" while no step is open, turns it back on. The page only shows the run. The orchestrator's questions are answered in the chat.

On a window 620px wide or narrower the steps fill the page, and a click opens the row's detail in a panel that slides over it. "Steps" at its top, Escape or the browser's Back button slides it back and turns following on. While a step waits for an answer, its question is pinned over the steps.

## Usage

Python 3.9 or later, nothing to install. In a session, ask for it: "show me the run".

From a terminal, pass a run directory, or `.agent-runbooks/runs` for the latest run in it:

```bash
python3 skills/runbook-viewer/view.py .agent-runbooks/runs/20261003-add-version-constant
```

It starts the page and prints its `http://127.0.0.1:<port>/` address. The page server stops on Ctrl-C, or after 30 minutes with no page open. `--idle-minutes N` changes that limit, `0` turns it off, and `--port N` picks the port.

## Contents

- [`SKILL.md`](SKILL.md): how the page is started
- `view.py`: the server. `test_view.py` holds its tests: `python3 -m unittest test_view`
- `page.html`, `page.js`: the page, plain HTML, CSS and JavaScript, light or dark as the system is. The server sends a Content-Security-Policy that keeps the page off other origins, and it answers only requests to a `127.0.0.1` or `localhost` Host
- `marked.umd.js`: [marked](https://github.com/markedjs/marked) 18.0.14, the markdown renderer, vendored as published, MIT licence in [`marked-LICENSE.md`](marked-LICENSE.md)
- `InterVariable.woff2`: [Inter](https://github.com/rsms/inter) 4.1, the page's text font, SIL Open Font License in [`Inter-LICENSE.txt`](Inter-LICENSE.txt)
- `JetBrainsMono-Regular.woff2`: [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono) 2.304, the font of code, file names and log lines, SIL Open Font License in [`JetBrainsMono-LICENSE.txt`](JetBrainsMono-LICENSE.txt)
