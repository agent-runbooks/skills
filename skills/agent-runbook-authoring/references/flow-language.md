# Writing flow.py

`flow.py` declares the steps of a runbook in Python, on top of the engine `agent_runbooks.py`, which is copied from this skill unchanged or declared from PyPI as `template.md` shows, and imported as `agent_runbooks` either way. It writes the flow as one generator that calls the steps. `flow.py` is also the command the orchestrator runs: the engine gives it `start`, `reply`, `answer`, `interrupted`, `relaunch`, `log`, `status`, the call without a command that resumes the run, `--check` and `--executors`. This is the language of engine 2.x. The 1.x language and how to port from it are in [`CHANGELOG.md`](../CHANGELOG.md).

```python
#!/usr/bin/env python3
"""Steps and the flow of runbook-<name>. Run with --help for the commands."""

from agent_runbooks import Runbook, StepFailed, end, files, foreach, parallel

rb = Runbook()

rb.inputs(brief=str, repo=str, reviewer='other', maxFixRounds=2)

careful = rb.executor('careful', 'decides which findings to fix, high effort where the tool has one')
rb.executor(
    'other',
    'reviews code, a model from another vendor than the orchestrator, through the tool that launches it, '
    'working directory = repo',
)

# An illustration of the language, not a real runbook. A complete one: runbook-review-loop/ next to this file.

# No executor: the orchestrator launches the step on the model its own settings pick.
implement = rb.step(
    'implement',
    prompt='prompts/01-implement.md',
    reads=['brief.md', 'working tree'],
    writes=['implement.md'],
)

review = rb.step(
    'review',
    prompt='prompts/02-review.md',
    reads=['implement.md', 'fixes.index', 'working tree'],
    writes=['review.md'],
    reply={'findings': {'type': 'integer', 'description': 'headings under ## Findings'}},
)

triage = rb.step(
    'triage',
    executor=careful,
    prompt='prompts/03-triage.md',
    writes=['triage.md', 'fixes.json'],
    reply={'to_fix': int},
)

fix = rb.step(
    'fix',
    prompt='prompts/04-fix.md',
    reads=['triage.md', 'rounds.md', 'working tree'],
    writes=['fix.md'],
)

ask_rounds = rb.human(
    'ask-rounds',
    writes='rounds.md',
    choices=['more rounds', 'stop'],
    reply={'rounds': {'type': 'integer', 'default': 1, 'description': 'how many more fix rounds'}},
    question='Fix rounds are spent, see `<run>/triage.md`. More rounds, and how many, or stop here?',
)


def second_review(ctx):
    """A branch: the reviewer the run's input picks, or the orchestrator's own pick when that one cannot run here."""
    try:
        return (yield review(executor=ctx.inputs.reviewer))
    except StepFailed:
        return (yield review())


@rb.flow
def main(ctx):
    yield implement()
    budget, used = ctx.inputs.maxFixRounds, 0
    while True:
        reviews = yield parallel('reviews', a=review(), b=second_review)
        if reviews.a.findings + reviews.b.findings == 0:
            return end('ready', f'read {files(reviews.a)["review.md"]}')
        t = yield triage(reviews=reviews, round=used + 1)
        if t.to_fix == 0:
            return end('ready', 'read <run>/triage.md')
        if used >= budget:
            a = yield ask_rounds()
            if a.choice == 'stop':
                return end('needs_attention', 'read <run>/triage.md')
            budget += a.rounds
        # Each fix changes the working tree, so one at a time; a finding that cannot be fixed stays in the index.
        yield foreach('fixes', over='fixes.json', body=fix(), max_concurrent=1, on_item_failure='skip')
        used += 1


if __name__ == '__main__':
    raise SystemExit(rb.main())
```

## `rb.inputs(...)`

The inputs of a run, by name. A type (`str`, `int`, `bool`) is a required input. A value is a default of its type. `start` takes the inputs the orchestrator was given, applies the defaults, refuses wrong types and unknown names, and records the result. `repo` is always among them. The flow reads them as `ctx.inputs.<name>`. An input named `executors` raises `ValueError`: under that key `start` takes the run's executor descriptions, see below.

## `rb.executor(name, description)`

Declares an executor and returns it for the steps to take: `coder = rb.executor('coder', '…')`. Its name is what `state.json`, the log and the launches record; it is letters, digits, `_ . -`, and a malformed or taken one raises `ValueError`.

An executor is optional: a step without one is launched as any subagent of the orchestrator's own, by its general settings. Declare one when the step needs launch settings of its own, or when the human's rules should match its kind of work. The description says what the executor does, `finds call sites, no judgement`, and names only what the step requires: a model, an effort, a working directory, another tool. A named model overrides the one the human picked, so name it only when the step needs that one: `the strongest model of the vendor, high effort`. A constraint narrows the choice without naming one: `a model from another vendor than the orchestrator`. The engine prints ``launch step `<call>` as a new subagent, executor `<name>`: <description>`` with every launch of its steps, so the orchestrator never looks it up.

Name a tool by what it is, with a harness's name for it in brackets at most: a description that says only `the Agent tool` runs in one harness. A step takes the executor, so it is declared before the steps that use it. A call picks another with `executor=`: `review(executor=other)`, or by name when a run input picks it, `review(executor=ctx.inputs.reviewer)`.

A run can take another description for a declared executor, which sends this run's reviews to another vendor, for example. `start` reads it from `executors` among the inputs:

```
python3 flow.py <run> start '{"brief": "brief.md", "repo": "/tmp/x", "executors": {"other": "reviews code, the strongest model of another vendor, working directory = repo"}}'
```

- The description replaces the declared one whole, for every call of that executor in the run, the calls that pick it with `executor=` included. Nothing is merged, so it carries what the declared one said and the run still needs, such as the working directory.
- The engine records it in `state.json` and prints it with every launch from there: a resume in a new session prints the same description. An executor the run was given nothing for is read from `flow.py` on every command.
- A name `flow.py` does not declare, or a description that is not one line of text, refuses the start, naming the executor.
- A step with no executor has no name to take a description under. It stays with the orchestrator's settings and the human's instructions.

`python3 flow.py --executors` prints the declared executors with their descriptions, and what the orchestrator does with a request for another one: how `start` takes a description, that it replaces the declared one whole, and that it asks the human first when the request covers only some launches of an executor. The orchestrator runs it before `start` when the human asks for another model, tool or effort, since it never reads `flow.py`.

## `rb.step(name, ...)`

A step an executor runs. `rb.step` returns the step, and the flow launches it by calling it: `r = yield review()`. One step can be called from many places, each call a launch of its own.

Names of steps, groups and branch keys are letters, digits, `_ . -`, since they are parts of an address. Step names are unique across `rb.step` and `rb.human`: a malformed or taken one raises `ValueError` at declaration. A malformed group name or branch key stops the command when the group is reached.

Collection parameters `inputs`, `reads`, `writes` and `choices` take iterables, such as lists or tuples. A lone string raises `TypeError` naming the step and parameter. `rb.human(writes=...)` takes one file name as a string.

- `executor`: what `rb.executor` of this `flow.py` returned, or nothing. A name, or an executor of another `Runbook`, raises `TypeError`. Without one the launch line names no executor, ``launch step `<call>` as a new subagent``, the call's record holds `"executor": null`, and its cell in the status and the final table is empty.
- `prompt`: the step's prompt file, relative to the runbook directory.
- `inputs`: what the launch message carries beyond `repo`, `run` and the files. A string is the name of a run input, passed with its value. A `(key, value)` pair is passed as it is. A call adds lines of its own, see the flow below.
- `reply`: the fields the executor's JSON carries beyond `status`, each with a type, `{'passed': bool}`, or with the field's JSON Schema, `{'findings': {'type': 'integer', 'description': '…'}}`. A type is shorthand for `{'type': …}`: `bool`, `int`, `float`, `str`, `list`, `dict`. Anything else raises `TypeError` at declaration, and a field named `status` or `reason` raises `ValueError`: those are keys of the reply JSON. Any other name works, `id` and `files` included. From the fields the engine writes the reply's schema for each launch to `<run>/schemas/<NN>-<step>.json`, and the launch message gives its path as `reply schema: <path>`: the executor reads it, and a harness that can hold a subagent to a schema is given it. The schema is one closed object with every property required, `status`, `reason` and the fields, each field allowing null next to its own values: the form such harnesses accept for scalar fields. A `list` or `dict` shorthand gives an open array or object, which a harness that enforces schemas refuses: give such a field its full schema, `items` and closed `properties` included, or better, put the content in a file. A field's schema stands alone, without `$ref`. Its description says which go with which status, and the engine drops the nulls before recording. The flow reads the fields as `r.field`. A reply that is not one JSON object with a known `status`, or a `done` reply that lacks one of the fields or carries the wrong `type`, goes back to its executor once: `flow.py` prints a correction that the orchestrator sends into the executor's session, asking for the JSON only and not for the step's work again. A second such reply, or an executor that cannot be asked again, is recorded as `failed`, `invalid reply: <what is wrong>`, and reaches the flow as a failure. The check reads the schema written for that launch, not the current declaration. The engine checks nothing but the type: `enum`, `minimum` and the rest bind only where the harness enforces the schema, so the flow handles a value outside them. Keep to `type`, `enum` and `description` unless you know the harnesses the runbook runs in: some refuse a schema with `minimum` or `minLength` in it.
- `side_effects`: what the step does outside the tree and `<run>`: `'commit'`, `'PR comment'`. Such a step is never relaunched by the engine alone. Its `failed` or `blocked` reply, and its interruption, do not reach the flow: `flow.py` asks for the human's yes first, and `relaunch` opens the next attempt.
- `writes`: names of the files the step writes, `['checks.md']`. Each launch writes its own file, `<run>/<NN>-checks.md`, `NN` being its record's place in `state.json`: `02-checks.md`, then `04-checks.md` after a fix. Groups and items take places too, so the numbers have gaps where a group opened. Nothing is overwritten, and the run directory lists in the order things happened. The launch message gives the path as `write checks.md: <path>`. A declared file the launch did not write is not in `files(r)` of its result, nor in an index, and a later `reads` of the name gets the latest file that was written; the reply's line in `progress.md` says `did not write checks.md`.
- `reads`: names of the files the step reads. Another step's output is passed as the latest such file in the calling generator's scope, `read checks.md: <path>`, or as absent, `read checks.md: absent, no earlier step wrote it`; a step that reads its own name gets its previous pass in that scope. The scope is under Files. A step inside a group does not see its pass from an earlier group, which sits in that group's history: the flow passes it in, `a=review(previous=reviews.a)`, and the step reads `read previous/review.md: <path>`. A name no step writes is an input file under `<run>` and is passed as it is. `'working tree'` is not passed; it is there for the reader of `flow.py`.

## `rb.human(name, ...)`

A question to the human. No executor. `rb.human` returns the step, and the flow asks it with `a = yield ask_rounds()`. `flow.py` prints the question and the orchestrator asks it.

- `question`: the text, with the choices in it if there are any. `<run>/<name>` in it becomes the latest file of that name in the calling generator's scope, as for `reads`, and any other `<run>` the run directory.
- `choices`: the strings `a.choice` is one of. `flow.py` prints them with the question, the orchestrator maps the answer to one of them, and `answer` accepts it case aside. Without `choices` the step takes free text and `a.choice` is the words whole.
- `reply`: fields the orchestrator takes from the human's words next to the choice, declared as a step's `reply` is, with `choice` refused next to `status` and `reason`: `{'rounds': {'type': 'integer', 'default': 1, 'description': 'how many more fix rounds'}}`. `flow.py` prints each with its type and description, and `answer` then takes a JSON object, `'{"choice": "more rounds", "rounds": 2}'`. The flow reads them as `a.rounds`. A field the human did not give is its schema's `default`, or `None`. Only the `type` is checked, and a wrong one is refused, not recorded.
- `writes`: a file name the engine writes the human's verbatim words to, numbered like a step's output, for the steps that follow. The words are kept in `state.json` and the log either way: `answer <call> '<choice>' '<the words>'`, or `-` to read the words from stdin.

## `rb.code(name, ...)`

A step `flow.py` runs itself: a function of `flow.py`, called inside the command that reaches the step, whose return value is recorded as the call's reply. A result a fixed algorithm computes is a code step: the tests, a lint, a build, a git operation. It launches no executor, so it costs no model and no launch, and its result is only as trustworthy as what the function checks. Anything that needs judgement stays an agent step.

```python
import subprocess

from agent_runbooks import Runbook, StepFailed, end


def run_tests(ctx, target):
    with open(ctx.writes['tests.log'], 'w') as log:
        p = subprocess.run(ctx.inputs.checks, shell=True, cwd=ctx.repo, stdout=log, stderr=subprocess.STDOUT)
    return {'status': 'done', 'passed': p.returncode == 0}


tests = rb.code('tests', run=run_tests, reply={'passed': bool}, reads=['brief.md'], writes=['tests.log'])


@rb.flow
def main(ctx):
    r = yield tests(target='auth')
    ...
```

The function is a step and not code in the generator's body because the generator runs again from the top on every command: a command in its body runs on every command. A code step runs once, and its result is recorded with the call.

- `run`: a plain function `run(ctx, **kwargs)`. A generator function, a coroutine function, an async generator function, or anything that cannot be called raises `TypeError` at declaration.
- `reply`, `reads`, `writes`, `side_effects`: as for `rb.step`, checked the same way. There is no `executor`, `prompt` or `inputs`: the run's inputs are on `ctx.inputs`. A `writes` name `<name>.code.log` raises `ValueError`: that is the call's own log.
- `ctx`: `inputs`, a copy of the run's inputs; `run`, the run directory; `repo`, the `repo` input; `reads`, each name of `reads` to its path, resolved as for an agent step, or `None` when absent, `'working tree'` left out; `writes`, each name of `writes` to the path to write; `item`, a copy of the fields of the innermost foreach item, or `None` outside a foreach; `log`, the call's log; `attempt`, 1, then 2 after its process was lost; `address`, the call's address. Every path is absolute. Nothing on `ctx` runs anything: the function calls `subprocess` or plain Python.
- Keyword arguments of the call are the function's keyword arguments, as the flow passed them and not copied: a result is the object the yield returned, so `files(r)` and `address(r)` work on it. A signature that does not take them fails the call with a `TypeError`. The record keeps them as an agent call's are, as `<key>.<field>` and `<key>/<name>`, and what the function changes in them reaches neither the record nor the flow, which is replayed from the record.
- The function returns a dict: `status`, `done`, `failed` or `blocked`, a `reason` with a failure, and the reply's fields. It is checked before it is recorded: it is JSON as it is, so a set, a `Path`, a cycle, NaN, a dict with a key that is not a string, or a string that is not valid UTF-8 fails it; it is a dict with a known `status`; and a `done` result carries every field of `reply` with its `type`. Nulls are dropped, and a failure without a reason gets `no reason given`, as for an agent's reply. A result that fails the check fails the call, `invalid result: <what is wrong>`. There is no correction round: nobody is there to ask.
- `raise StepFailed('3 tests fail')` in the function fails the call with that reason, and `StepFailed(reply={'status': 'blocked', 'reason': ...})` with that reply. Any other exception, a `SystemExit` included, as a CLI's `main` raises it, fails it with `<type>: <message>`, the traceback in its log. A `KeyboardInterrupt` ends the command, and the call is left to the next one as a call whose process is gone. A failed or blocked code call reaches the flow as `StepFailed` at its `yield`, as an agent step's does, and one with `side_effects` asks the human first.
- Its stdout and stderr, the descriptors its child processes inherit included, go to the call's log, `<run>/<NN>-<name>.code.log`, and its stdin is at end of file: text that is not valid UTF-8 is written with backslash escapes, and nothing it prints reaches the orchestrator, which reads `flow.py`'s output as instructions. The working directory, the descriptors and `sys.stdout` and `sys.stderr` are restored after it. The log is not an output: it is not in `files(r)`, `reads` never resolve to it, and it is not passed on. What the next step needs goes into a file the step `writes`.
- `progress.md` gets `<call>: started (pid <N>)` when the call starts, and its result in the line an agent's reply gets.

### How a code step runs

Code runs inside whichever `flow.py` command reaches it: `start`, `reply`, `answer`, `relaunch` or the call without a command. `status` runs none. A command holds `<run>/state.lock` while it reads and writes the state, and releases it while code runs. A replay that reaches a code call records it as `running` with the command's pid, together with the groups and items that replay opened, runs it, records its result, and replays again. The launches and questions a replay proposes are recorded and printed only by a replay that reaches no code. So a chain of code calls runs in one command, and an agent step in a branch next to a code call is launched once the code is done. One code call runs at a time in a command, so a group that fails stops its other code calls before they start.

Another `flow.py` command on the same run, such as a `reply` for a parallel agent step while a long command runs in the background, waits on the lock for moments only. It prints a code call that runs in another command as `running in another flow.py command, code steps: ...`, and it may run another code call that is ready: branches of a parallel and items of a foreach that the flow made concurrent may run in different processes at once, as agents do. No call is run by two commands.

At most once per attempt. A recorded result is never run again, but the process can end after the function returned and before its result was saved. The next command closes a running code call whose process is gone, by its pid, as `interrupted`, with the note `owner process lost`, and runs the next attempt, `@2`, at once; with `side_effects`, the human is asked first, as for an interrupted agent step. A call whose previous attempt lost its process too is closed `failed`, `the owner process disappeared without saving a result twice`, and no further attempt opens; a relaunch on the human's yes counts afresh. So a code step without `side_effects` tolerates a repeat: a function that creates something checks first whether the earlier attempt made it. The function waits for the child processes it starts before it returns. The engine kills nothing, and does not promise that a repeat after a kill is safe. The pid alone identifies the process, so a pid reused by another process keeps the call waiting.

A code call costs what an agent reply costs in its own command: one replay, one load and two saves of `state.json`. A chain of K code calls in one command costs what K replies cost in K commands; the CHANGELOG entry of 2.1.0 gives a measurement.

## `@rb.flow` and `yield`

`@rb.flow` marks the flow: a generator function `main(ctx)`, one per runbook. A function that is not a generator raises `TypeError`. The run begins where the generator begins and ends where it returns.

Every command runs `main(ctx)` again from the top against the calls recorded in `state.json`, and drops the generator at the first call that is not done. A call that is done returns its recorded result at once, so the generator walks to where the run is, and a call with no record is launched. Local variables are recomputed on that walk, not kept. In the example above, `budget, used = ctx.inputs.maxFixRounds, 0` runs on every command, `used += 1` runs once per round already recorded, and `budget += a.rounds` takes `a.rounds` from the recorded answer, so both stand where the run left them.

So the generator computes from `ctx` and what its yields return, and acts on the world only through its yields:

- An action in its body repeats on every command: a file it writes, a command it runs, a `print`. An action belongs in a code step.
- A dropped generator is closed, so a `finally` or a `with` around the `yield` it stopped at runs on every command, once or more, not at the end of the run. A bare `except:` around a `yield` catches that close, `GeneratorExit`; `except StepFailed` is the one a flow needs.
- The clock, a directory listing, a file it reads, the order of a `set`, which differs between processes, or module-level state it changes gives another answer on the next command, and the replay goes another way than the run went.
- A branch on what a step found is a reply field: the field is checked against the step's schema and recorded with the call, while a file is read again on every command and can change on disk in between. The engine does the same for the `over` of a foreach, see Groups.

- `r = yield step(...)` launches the step and returns once its reply is `done`. `r` has the reply's fields as attributes, `r.findings`, and `r.choice` for a human step, and nothing else. What the engine knows of the call is read through two functions: `files(r)`, each name the launch wrote with its path, and `address(r)`, the call's address. Both take every result a yield returns and an item of a foreach, and raise `TypeError` for anything else.
- Keyword arguments of a call are lines of its launch message. A JSON value is `<key>: <value>`: `round=used + 1` is `round: 1`. A result, or a dict or list holding results, passes its fields and files, see Files. `executor=` picks an executor for this call: what `rb.executor` returned, or the name of a declared one. An undeclared name, or any other value, stops the command as a defect of `flow.py`.
- A `failed` or `blocked` reply is thrown into the generator at that `yield` as `StepFailed`: `e.id` is the call's address, `e.status` and `e.reason` are the reply's, `e.reply` is the whole reply. A `try`/`except StepFailed` around the `yield` handles it. A failure no generator handles ends the run `failed`, and the human is pointed at `progress.md`. A generator raises `StepFailed('<reason>')` itself to fail its branch or item.
- `return end('status', 'read <run>/checks.md')` ends the run. The second argument is what `flow.py` tells the orchestrator to report, with `<run>/checks.md` replaced by the latest `checks.md` in `main`'s scope and any other `<run>` by the run directory. A file written inside a group is not in that scope: name it through the result, `f'read {files(reviews.a)["review.md"]}'`. Returning anything else from `main` is a defect of `flow.py`. Describe every status under End of run in `SKILL.md`, `failed` included. Under the report, `flow.py` prints the run's final state as a markdown table for the human: each step with its executor, time, result and links to its files, the branches and items of a group indented under it. `flow.py <run> status [--tail N]` prints the same rows as plain text at any point of the run, and changes nothing.
- A loop is a `while` with its budget in local variables: `budget, used = ctx.inputs.maxFixRounds, 0`, `used += 1` per round, `budget += a.rounds` when the human grants more. A retry is the same around a `try`/`except StepFailed`, counting its failures. Every loop has a budget and a way out: a human step, or a `return end(...)`.

## Groups

`reviews = yield parallel('reviews', a=review(), b=second_review)` launches the branches together and returns once every branch is done. A branch is a step call, or a generator function `(ctx)`, a chain of calls whose `return` value is the branch's result. The result has one attribute per branch key: `reviews.a` is the call's result, `reviews.b` what `second_review` returned. The result has nothing else on it, so any branch key the naming rule allows works. Branches read what the generator around them wrote before the group. A branch that changes the working tree runs in a group where no other branch reads the tree; branches that do not touch it may run next to it.

`done = yield foreach('fixes', over='fixes.json', body=fix(), max_concurrent=1, on_item_failure='skip')` runs the body for each item of the JSON array in the file `over`, and returns once every item has ended.

- `over`: a name resolved as `reads` are, or a path, such as a result's file. The file holds objects with a unique `key` of letters, digits, `_ . -`, at most `max_items` of them, 50 by default. The engine reads it once, when the foreach opens, and records its items with the foreach, so a later change to the file does not reach the run. A file that is absent, not such an array, or too long fails the foreach with that reason, which the flow can catch as any `StepFailed`.
- `body`: a step call, whose reply is the item's reply, or a generator function `(ctx, item)` that reads the item's fields as `item.<field>` and whose `return` value, a JSON value, is the item's reply. A step launched in an item gets the fields of the innermost item as lines of its message, `key: f1`, `title: off by one`.
- `max_concurrent`: how many items run at once, 4 by default. A body that changes the working tree takes 1.
- `on_item_failure`: `'fail'`, the default, fails the foreach when an item fails. `'skip'` keeps the failure as the item's outcome and goes on.
- The result has `items` in the order of the file, each with `key`, `status` (`done` or `failed`), `reply` and `reason`; `files(item)` gives the files of the item's latest done launches. `files(done)` holds the index, see Files.

`max_concurrent` and `max_items` below 1, or another `on_item_failure`, stop the command as a defect of `flow.py` when the foreach is reached.

Groups nest: a parallel in a foreach item, a foreach in a branch or an item. A loop that reaches a group again opens a new one.

One failure rule for both. A branch or an item that does not handle a `StepFailed` fails its group: nothing new is launched in it, a question asked in it is withdrawn, the launches already running are waited for and their replies recorded, and then the group throws that `StepFailed` into the generator that yielded the group. A chain cut short is `cancelled` in the parallel's record. In the foreach's index an item cut short is `cancelled`, and one that never started `not_started`.

## Files

`reads` resolve in a scope. A name another step writes is passed as the file of the latest done launch in the calling generator's own history, then in the histories of the generators around it as they stood when they yielded the group: a branch sees what `main` wrote before the parallel, an item what was written before the foreach. Never a sibling branch's or a child group's.

So a group's files are not in the history of the generator that yielded it. A step after the group gets them by taking the group's result as a keyword argument: `yield triage(reviews=reviews, round=used + 1)` puts these lines into its message, between the step's own inputs and the `write` lines, and its `read` lines after the `reads`:

```
reviews.a.findings: 2
reviews.b.findings: 1
round: 1
write triage.md: /tmp/try/05-triage.md
write fixes.json: /tmp/try/05-fixes.json
read reviews.a/review.md: /tmp/try/02-review.md
read reviews.b/review.md: /tmp/try/04-review.md
```

A step's result passes its fields as `<key>.<field>: <value>` and its files as `read <key>/<name>: <path>`. A parallel's result passes each branch under `<key>.<branch>`, a dict or a list holding results each entry under `<key>.<entry>`, its plain values as `<key>.<entry>: <value>`. A foreach's result passes its index, `read <key>/fixes.index: <path>`; one of its items, `done.items[0]`, passes its `key`, `status`, `reply` and `reason` as `<key>.<field>` and its files as `read <key>/<name>`, and `done.items` passes them all under `<key>.0`, `<key>.1`. Two calls of one step in two branches thus arrive without renaming, and the prompt names them `reviews.a/review.md` and `reviews.b/review.md`. The `reads` lines stay unprefixed.

What a launch is told is computed when it is launched and recorded with it, so the order in which the branches replied never changes it.

The index of a foreach is `<run>/<NN>-<name>.index.json`, written when the foreach ends, done or failed: one entry per item in the order of the file, with `key`, `status` (`done`, `failed`, `cancelled`, `not_started`), `reply`, `reason` and `files`. In the scope of the generator that yielded the foreach it is the name `<name>.index`: a step with `reads=['fixes.index']` gets it, and so does `<run>/fixes.index` in an end report or a question.

## Addresses and attempts

Every call has an address, its path through the flow. `flow.py` prints it with the launch or the question, and `reply`, `answer`, `interrupted` and `relaunch` take it.

- `main/implement`: a call `main` yields.
- `main/triage#2`: the second call of `triage` in the same run of the same generator, the next round of a loop. The counter is per generator and per name.
- `main/reviews/a`: branch `a` of the parallel `reviews`, a step call. `main/reviews/b/review` and `main/reviews/b/review#2`: calls in branch `b`, a chain.
- `main/fixes[f1]/fix`: the call in item `f1` of the foreach `fixes`. `main/fixes#2[f1]/fix` when the loop reaches the foreach again.

The address depends on the flow and the recorded replies alone. Printed commands quote it for the shell, since `#` and `[` mean things there.

An interrupted launch, or a relaunch on the human's yes, opens a new attempt of the same call: `main/fixes[f1]/fix@2`, the first attempt being the plain address. The new attempt writes new numbered files, and its message ends with `The tree may hold a partial earlier attempt.` Commands take the latest attempt only, and name it when given another: `call main/fixes[f1]/fix is a closed attempt (interrupted); the latest attempt is main/fixes[f1]/fix@2`. The flow never sees attempts.

- `interrupted <call>` takes a running agent step, never a code step: `flow.py` closes a code call whose process is gone itself, see `rb.code`. A step without `side_effects` is launched again at once. One with `side_effects` asks the human first, as its failed reply does: ``ask the human: step `main/commit` has side effects and ended interrupted. On yes: <python> <runbook>/flow.py <run> relaunch main/commit. On no: <python> <runbook>/flow.py <run> log '<their decision>' and stop.``
- `relaunch <call>` takes only a closed call the run is asking the human about, never one still running or in a group that has failed.
- A question asked inside a group that fails is closed as `cancelled`, and `flow.py` prints ``withdraw the question `main/group/c/ask`: its group failed; tell the human no answer is needed``.
- A step with `side_effects` whose question a failing group drops is noted `cancelled with its group`, in its record and in `progress.md`, and `relaunch` refuses it. When the human was asked about it, `flow.py` prints ``withdraw the question whether to relaunch step `main/group/p`: its group failed, and it is not relaunched; tell the human no answer is needed``.

## Sessions

By default every launch is a new subagent, which knows what its message and the files tell it. A call can instead run in the session of an earlier call, with everything that executor read and decided still in its context:

```python
impl = yield implement()
last = impl
while True:
    r = yield review()
    if r.findings == 0:
        return end('ready', 'read <run>/review.md')
    last = yield continue_session(last, fix())
```

Both functions are imported from `agent_runbooks` next to `parallel` and `foreach`. They take the result of an earlier call and a step call, and return that call for the flow to yield, or to give a `parallel` as a branch or a `foreach` as its body. The call keeps its keyword arguments, `executor=` included.

- `continue_session(<result>, <call>)`: the step's message goes into the session of the call the result is from, as a follow-up message. `flow.py` prints ``send step `main/fix` as a follow-up message into the session of `main/implement`, not as a new launch, executor `coder`: <description>``, without the executor part for a step that has none.
- `fork_session(<result>, <call>)`: the step runs in a new session that starts with a copy of that one. `flow.py` prints ``launch step `main/variants/a` as a fork of the session of `main/implement`, a new session that starts with a copy of that conversation, executor `coder`: <description>``.

The result is what the yield of an earlier call of an `rb.step` step returned, a branch of a parallel that is such a call included: `reviews.a`. A human step, a code step, a group and an item of a foreach have no session. The call is a call of an `rb.step` step too, with the executor that ran the earlier one, since another model cannot take over a session. Two calls with no executor count as the same one. `None` in place of the result leaves the call a new subagent, so the first round of a loop can pass `last = None`. Any other result, another executor, or a call wrapped twice stops the command as a defect of `flow.py`.

The message is the whole step message, the same as for a new subagent, so the prompt of such a step reads well both in a session that did the earlier work and in a fresh one. The call reads and writes its numbered files like any other.

A session belongs to the launch that opened it: a new subagent, or a fork. A call that continues `main/fix`, which itself ran in the session of `main/implement`, goes into the session of `main/implement`, and the launch line names that one. A session is copied as it stands when the fork is made, with every call that ran in it since.

A call that continues a session has it to itself while it runs. `flow.py` launches no second call into that session and no fork of it during that time, and never launches the two together: it stops the command as a defect of `flow.py`. Branches of a `parallel` and items of a `foreach` with `max_concurrent` above 1 are where this happens. The check looks at the calls open when a call is launched, so such a flow may pass on one run and stop on another. A fork needs the session it copies only at launch, so the session is free while its forks run, and forks of one session launch together:

```python
variants = yield parallel(
    'variants',
    a=fork_session(impl, fix(approach='minimal')),
    b=fork_session(impl, fix(approach='rewrite')),
)
best = yield choose(variants=variants)
```

`approach` is an ordinary keyword argument, a line of each message, which is what makes the forks differ. Forks share the working tree unless the runbook gives each its own, so forks that change files need a worktree each, or steps that write their variant to a file and leave the tree alone. In a `foreach`, a body of `fork_session(impl, fix())` forks once per item, and `continue_session(impl, fix())` with `max_concurrent=1` runs the items one after another in one session.

The orchestrator may not be able to do what the line asks: the session is gone, its tool cannot message a finished subagent or cannot fork a session, or it resumed the run and does not know the old ids. Under the message `flow.py` prints the command for that case. The orchestrator launches a new subagent with the same message and records the reply with `reply <call> --new-session`. After that:

- A call that ran as a new subagent has a session of its own, and a later call that continues it goes there. This is why the loop above passes `last` and not `impl`: the round after such a call continues that call's session.
- A session that could not be continued takes no more messages. A later call that continues it is launched as a new subagent, and `progress.md` says `launched as a new subagent, the session of main/implement takes no more messages`. A fork of it is still tried, since a tool may copy a session it cannot message. A fork that could not be made says nothing of the session it was to copy, which may still take messages.
- The next attempt of a call, `@2`, asks again for what the flow asked, under the same rules: the same session, a new fork of it, or a new subagent when that session takes no more messages by then.

The `reply` command of a call that continues or forks a session has `--session '<…>'` before the JSON, for the id the orchestrator's tool gave the subagent. A call that ran in a session reports that session's id, and one that ran as a new subagent or a fork its own. The engine records it with the session and prints it in a later launch line, ``… the session of `main/implement`, id `a1b2c3` …``. It is a hint for an orchestrator in a new session, and the fallback covers a tool that does not know it.

What a tool can do with a subagent's session differs between harnesses and changes with their releases, so a runbook never depends on it: a call the orchestrator cannot continue or fork runs as a new subagent.

A continued session grows with every round: it carries each earlier message and whatever the executor read, and the harness compacts it on its own terms. It also keeps the mistakes of its first pass. A reviewer stays independent of the coder by having a session of its own, so pick the calls that gain from the context and leave the rest as new subagents.

## Files of a run

- `state.json`: format 2. The run's inputs, the executor descriptions `start` was given, its status (`running`, `waiting_for_human` or the end status), and `calls`, one record per attempt in the order they were opened: steps, human steps and code steps, and the records of parallels, foreaches and items. Each holds `id` (the address), `attempt`, `kind` (`step`, `human`, `code`, `parallel`, `foreach` or `item`), `step` and `status`; a launch holds the contract its executor was given, the replies, the replies that did not pass the check; a code call the same contract without an executor, its result, the `pid` of the process that runs it and its `log`. A step's record also holds its executor session, see [`progress-file.md`](progress-file.md). Written by `agent_runbooks.py` only. An engine that reads another format refuses the run, and `start` refuses a directory that holds a `state.json`.
- `progress.md`: the inputs and a text log: one line per executor description `start` was given, then one per launch, reply, question, answer and end. Append-only, for humans.
- The steps' output files, `<NN>-<name>`, the indexes, `<NN>-<name>.index.json`, the logs of code calls, `<NN>-<name>.code.log`, and the input files under their own names.
- `schemas/<NN>-<step>.json`: the JSON Schema of each launch's reply. Written by `agent_runbooks.py` only.
- `state.lock`: the lock a command holds while it reads and writes the state.

## Checking

`python3 flow.py --check` from the runbook directory: a flow is declared, `repo` is an input, every `inputs` name is declared, every prompt file exists, every human step has a question, and `prompts/common.md` exists when an agent step is declared. Declaration mistakes, such as a malformed name, a step's executor given by name, a reserved or untyped reply field, a lone string, or a code step's `run` that is not a plain function, raise when `flow.py` is loaded, naming the step and the parameter. Routes are Python and are not checked.

A defect found while the flow runs, such as an exception in a generator, a yield of something that is neither a call nor a group, or a value a call cannot pass, stops the command with `This is a defect in flow.py: report it to the human and stop.` and the command that resumes the run once it is fixed. What the command recorded is kept, so after `flow.py` is fixed, `flow.py <run>` goes on from there.

During a run, change `flow.py` only to fix a defect the engine reported. The replay runs the current flow against the recorded calls. A record whose kind or step differs from what the flow yields at its address stops the command: `flow.py changed under this run. Start a new run.` Any other change sends the run down the new path without a word.

Walk the flow by hand before the first run all the same:

```
python3 flow.py /tmp/try start '{"brief": "brief.md", "repo": "/tmp/x", "maxFixRounds": 1}'
python3 flow.py /tmp/try reply main/implement '{"status": "done"}'
python3 flow.py /tmp/try reply main/reviews/a '{"status": "done", "findings": 2}'
python3 flow.py /tmp/try reply main/reviews/b/review '{"status": "blocked", "reason": "no other vendor here"}'
python3 flow.py /tmp/try reply 'main/reviews/b/review#2' '{"status": "done", "findings": 1}'
```

A file the flow reads, such as the `over` of a foreach, has to exist before the reply of the step that writes it: write it at the path the launch printed, `write fixes.json: /tmp/try/05-fixes.json`. Feed the walk every path: a failed reply, an invalid reply twice, an interruption, a human answer, the loop budget running out, an item that fails. Code steps run during the walk for real, so point `repo` at a throwaway copy when they change it, and make each fail once.
