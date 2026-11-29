# Runbook template

A runbook is a skill directory:

```
runbook-<name>/
  SKILL.md          the procedure for the orchestrator: inputs, rules, executors, end of run
  flow.py           inputs, executors, steps and the flow in Python, and the command the orchestrator runs
  agent_runbooks.py the engine behind flow.py, copied from this skill
  prompts/
    common.md       what every executor reads first: project preamble, executor constraints
    <nn>-<step>.md  one file per step: the task, the deliverable, what the reply's fields mean
```

Angle-bracket parts are filled by the author. Three things are copied from this skill as they are, so the runbook runs where this skill is not installed: the "Execution rules" section below into `SKILL.md`, the "Executor constraints" section below into `common.md`, and [`agent_runbooks.py`](agent_runbooks.py) into the runbook directory. An author with several runbooks can take the engine from PyPI instead of copying it, see [The engine from PyPI](#the-engine-from-pypi). `flow.py` is written per runbook, see [`flow-language.md`](flow-language.md). It declares the inputs and the executors too, so `SKILL.md` has no Executors section.

Three placeholders are never filled by the author. `<repo>` is the repository the steps work in: the directory the runbook is invoked in, or an input when the code lives elsewhere, in a worktree for instance. It is always among the run's inputs. `<run>` is the run directory. `<skill>` is the directory this `SKILL.md` was loaded from. In prompts, repository files are `<repo>/…`, input files are `<run>/…`, and step outputs are named without a path, `checks.md`: the launch message gives each its numbered path.

## SKILL.md

````markdown
---
name: runbook-<name>
description: <What this runbook does, in one sentence, and the inputs it takes.>
---

# <Name>

<One paragraph: what the run leaves behind and in what state.>

## Inputs

- `repo`: <the repository root, or how it is chosen>
- `<input>`: <where it comes from, how to ask if missing. A text longer than a line is saved to `<run>/<name>.md` and passed to `start` as that file name>
- `run-id`: given only to resume an interrupted run
- `executors`: given only when the human asks for another model, tool or effort for part of this run, as Starting in the Execution rules says
- Smoke input: <a small input with a predictable path through the flow. Who cleans up after it>

## Run directory

`<the directory this session started in>/.agent-runbooks/runs/<YYYYMMDD>-<slug>/`. Slug: <how it is formed from the inputs, kebab-case>.

## Execution rules

<copied from agent-runbook-authoring/references/template.md>

## Steps

Declared in `flow.py` next to this file: inputs, executors, steps with their prompts, what each reads and writes, and the flow that calls them. `flow.py` drives the run and prints, for every launch, the step's executor and its description, if the step has one. This section is a pointer, not a copy.

## End of run

- `<status>`: <what it means, what the human reads next, what the human does>
- `failed`: <always present: a step failed or was blocked, or the human stopped the run>
````

## Execution rules

You are the orchestrator of this run. Orchestrating takes a session that can launch subagents and learn when they finish. If yours cannot, stop and say so. During the run you do only these things:

- run `python3 <skill>/flow.py …` as written below
- save the input files the Inputs section names into the run directory `start` created
- launch steps as subagents, with the message `flow.py` prints, and with the reply schema where your tool takes one
- send a step's message into the session of an earlier step, or into a fork of it, when `flow.py` says so
- send an executor the correction `flow.py` prints for its reply
- read a step's output file only to quote it to the human
- ask the human, and report the end of the run
- show the human the run's status, as the Status group below says

Nothing else. No command beyond these, no reading of `flow.py`, `state.json`, `progress.md` or the prompt files, no editing of anything in the run directory. `<skill>` is the directory this `SKILL.md` was loaded from.

Starting

- The human asks to run part of this run's work on another model, tool or effort: before `start`, run `python3 <skill>/flow.py --executors`. It lists the runbook's executors with their descriptions. For each executor the request is about, write a one-line description that makes the change and keeps the rest of the listed one. Pass them to `start` among the inputs: `"executors": {"<name>": "<description>"}`. `flow.py` prints that description with every launch of the executor to the end of the run, after a resume too. When the request covers only some of those launches, such as the first review alone, tell the human the description would hold for all of them, and ask whether to pass it. A part of the request no executor covers is the human's instruction for the steps `flow.py` lists with no executor.
- The run directory is `.agent-runbooks/runs/<YYYYMMDD>-<slug>` under the directory your session started in, with today's local date. Run `python3 <skill>/flow.py <run> start '<the inputs you were given, as one JSON object>'` first, with every input the Inputs section saves to a file given as that file name: it creates the directory, or refuses because it exists, in which case add `-2`, `-3` to the name and start again. Then save the input files the Inputs section names into the directory it created.
- Resume: `python3 <skill>/flow.py <run>`.

flow.py

- It keeps the state of the run and prints what to do: which steps to launch, with which executor and what message, whom to wait for, what to ask the human, or that the run has ended. Do all of what it prints, then wait. Every command it asks you to run next is printed in full.
- A `flow.py` command may run long, because it runs the runbook's code steps itself. Run it with the largest timeout your tool accepts, and wait for it as for a step. If your tool moves it to the background and tells you when it exits, wait for that. If your tool killed it, run `python3 <skill>/flow.py <run>` and do what it prints. Never start a second `flow.py` for a call that is running.
- `flow.py` names a code step running in another `flow.py` command. It is not a subagent: wait for that command, and never run `interrupted` for it.
- An executor is a named way to launch a step as a new subagent. Its description says what the executor does and binds what it names: a model, a tool, an effort, a working directory. The rest you pick as for any subagent of yours, by your settings and the human's instructions for that kind of work. A step listed with no executor is launched the same way, by your general settings: its name says nothing about the model. Never ask the human to pick a model, and do not pass your own model only because none is named.
- A step's message arrives: take the last JSON object in it and run the `reply` command printed for that step with that JSON. No JSON object in the message: pass `{}`. When the printed command has `--session '<…>'` before the JSON, replace `<…>` with the id your tool gave the subagent that ran the step, an agent id, a session id or a thread id. Leave the flag out if the tool gave none. Any JSON argument, for `start`, `reply` or `answer`, with a single quote (`'`) in it goes through stdin: put `-` in place of the JSON and pass the JSON on stdin, in a POSIX shell with a quoted heredoc. One argument of a command at most.
- The human answers a question: map the answer to one of the choices `flow.py` listed, ask again if none fits, and run the `answer` command printed with that choice and the human's words verbatim. A free-text question takes the words alone. When `flow.py` lists fields with the question, the command takes a JSON object in place of the choice: the choice and the fields the human gave. A field they did not give is left out, never guessed. `flow.py` keeps the words and writes them where the steps that follow read them.
- A reply did not pass the check: `flow.py` prints a correction. Send it to the subagent that ran the step, as a follow-up message in its session, not as a new launch, and wait for its answer the way you wait for a step. Its answer goes to the same `reply` command. If your tool cannot send a message to a subagent that has finished, run the command `flow.py` printed for that case instead. An executor that only relays another agent's reply passes the correction on to that agent, in its session, and returns its answer verbatim.
- `flow.py` prints a step to send into the session of an earlier step, in place of a new subagent: send the message to the subagent that ran the step `flow.py` names, as a follow-up message in its session, and wait for its answer the way you wait for a step. An executor that only relays another agent's reply passes the message on to that agent, in its session, and returns its answer verbatim.
- `flow.py` prints a step to launch as a fork of the session of an earlier step: start a new session that begins with a copy of the conversation of the subagent that ran that step, and send the message there. This takes a tool that copies a subagent's session. A tool that copies your own conversation cannot do this.
- For both, `flow.py` prints the id it has for the session, if it has one. Try it even when it comes from an earlier session of yours. If the session is gone, your tool does not know the id, or it cannot send the follow-up or make the fork, launch the step as a new subagent with the same message and record its reply with the `--new-session` command `flow.py` printed for that case.
- A running step's executor is gone, because the session is new or the tool reports it dead: `flow.py <run> interrupted <call>`, with the address `flow.py` printed for that launch, such as `main/review#2`, in single quotes, since `#` and `[` mean things to a shell. Executors you launched in this conversation are not gone: wait for them.
- You departed from these rules, or did something `flow.py` does not know about: `flow.py <run> log '<one line>'`.

Launching

- Launch every step `flow.py` lists, with its executor when one is named, in the way the line above its message says. Send exactly the text between `--- message ---` and `--- end of message ---`. Add nothing, apart from lines your harness or your own rules require in every subagent prompt. An executor that only relays another agent's reply gets one more line: "Return the agent's final message verbatim."
- Steps `flow.py` lists together are launched together, in one turn.
- The message names a `reply schema` file. If your subagent tool can hold a subagent's final message to a JSON schema, give it this one: the path, or the file's content when the tool takes only that. Otherwise leave the file to the executor.

Waiting

- Waiting costs zero turns. Pick the branch that matches your harness.
  - You can launch a subagent in the background and get woken up when it finishes, and ending your turn does not end your session: launch the ready steps that way and end your turn. On a wake-up, record the reply, do what `flow.py` prints, end your turn.
  - Otherwise, which includes running nested in another agent where the end of your turn is the end of your run: launch the ready steps in the foreground, in parallel if your harness allows several calls at once, otherwise one after another. Set every timeout or yield parameter your tool accepts to 24 hours or its maximum. If a call returns while the step still runs, call the wait again and do nothing else.
- Either way the step's completion is the only event. No polling, no sleeping, no reading ahead, no status messages while it runs. An hour-long step is a normal working state.

Status

- By default, show no status during the run: the final state comes with `end`.
- Before you ask the human a question, run `flow.py <run> status --tail 10` and show its output as it is, in a code block, above the question.
- If the human asks to see the progress after every step, run `flow.py <run> status --tail 10` after every `flow.py` command that launches or ends a step (`start`, `reply`, `answer`, `interrupted`, `relaunch`), and show its output as it is, in a code block, with no commentary. Never while waiting for a step.
- If the human asks for the status: `flow.py <run> status`, its output in a code block.

Human steps and side effects

- `flow.py` tells you when to ask the human and what. Ask, then wait for the answer the way you wait for a step. A failed or interrupted step with side effects is relaunched only after the human says yes: `flow.py <run> relaunch <call>`, with the address the question names.
- `flow.py` tells you to withdraw a question: tell the human no answer to it is needed, and do not run its `answer` command.

Ending

- When `flow.py` prints `end`, report what it says to the human: the status, the run directory, the file to read. Then show the table it prints under that as it is, as markdown and not in a code block. The run is over and these rules no longer bind you.

## common.md

````markdown
# Common

<Project preamble. Where the conventions file is. What the inputs are and where the step finds them under <run>. What "the changes" means for review: which diff, what to exclude. How the project checks are run, what counts as skipped, and where their output goes in a report. Four or five sentences.>

## Executor constraints

<copied from agent-runbook-authoring/references/template.md>
````

## Executor constraints

You run one step of a larger procedure. The project's procedures for task cycles, review and commit are not yours to start. Change repository files only as your step instructs, and leave the changes uncommitted unless it instructs a commit. A file name in your step's prompt is a name, not a path: the launch message gives a `write <name>: <path>` line for each file you write, and a `read <name>: <path>` line for each file you read, or says it is absent. Write other files only at the paths your launch message gives. Commits, pushes, comments, tickets and other external writes happen only when your step instructs them. Nobody will answer a question. If you cannot proceed, stop and reply `blocked`.

Your final message is one JSON object that fits the schema in the file your launch message gives as `reply schema`, and nothing else. `status` is `done` when the deliverable exists as described, `failed` when you tried and it does not, `blocked` when you cannot proceed. The schema lists every property as required: with `done`, `reason` is null and the other fields are set; with `failed` or `blocked`, `reason` is one line and the other fields are null. Explanations and evidence go into your step's output file.

## Step prompt file

````markdown
# <Step name>

<The task. Which files under <run> and <repo> to read. What to produce and where, under <run>. What a good result looks like. Two to six short paragraphs. A step that runs commands says where their exit codes and failing output go in its report. A file another step parses has its format stated, including what to write when there is nothing.>

<What `done` means for this step, and for each field the step's `reply` declares, what it says and how it is counted. One line each.>
````

The reply's JSON Schema comes from the step's `reply` in `flow.py`: the engine writes it to `<run>/schemas/<NN>-<step>.json` for each launch and gives the executor its path in the launch message.

## The engine from PyPI

From 1.4.4 each release of the engine is also on PyPI as `agent-runbooks`. From 2.0.0 the copy and the package are the same file, `agent_runbooks.py`, so `flow.py` imports the engine with the same line either way: `from agent_runbooks import ...`. A runbook can declare the release it needs instead of carrying a copy, and [uv](https://docs.astral.sh/uv/) downloads it once for every runbook that declares it. Such a runbook runs only where uv is installed; one with the copy needs only `python3`. Three things change:

- The runbook directory has no `agent_runbooks.py`, and `flow.py` declares the engine in a block under its shebang. The rest of `flow.py` stays as it is. Delete the copy when moving to PyPI: Python puts the script's directory first on its import path, so an `agent_runbooks.py` left next to `flow.py` is the engine that runs, and the pin is silently ignored.

  ```python
  #!/usr/bin/env python3
  # /// script
  # requires-python = ">=3.9"
  # dependencies = ["agent-runbooks>=2.5.0,<3"]
  # ///
  """Steps and the flow of runbook-<name>. Run with --help for the commands."""

  from agent_runbooks import Runbook, StepFailed, end, foreach, parallel

  rb = Runbook()
  # inputs, executors, steps


  @rb.flow
  def main(ctx):
      ...


  if __name__ == '__main__':
      raise SystemExit(rb.main())
  ```

- In the Execution rules copied into `SKILL.md`, every `python3 <skill>/flow.py` becomes `uv run <skill>/flow.py`. The commands `flow.py` prints start with `uv run` on their own.
- The author checks with `uv run flow.py --check` and walks the scratch run with `uv run flow.py`.

## Notes for the author

- Add `.agent-runbooks/` to the `.gitignore` of the directory the runs will live in when you create the runbook.
- A step that runs a command and reports the outcome (`passed`) is a code step, `rb.code`: its function runs the command, writes the exit code and failing output to a file it `writes`, returns the field, and changes nothing in the tree. A step that judges needs the model the judgement needs. A check that exists but cannot run (no binary, no dependencies installed) is a failure, not a skip.
- A step with side effects applies a file a former step wrote and takes no judgement calls. If it needs judgement, split it.
- Only one step at a time changes the working tree, and nothing reads the tree while it changes. Parallel readers are fine. A foreach whose body changes the tree takes `max_concurrent=1`.
- Every pass writes a new numbered file, so nothing is overwritten. A step that needs its previous pass lists its own output in `reads`. In a group, `reads` do not reach an earlier group's files, so the flow passes the previous pass in: `review(previous=reviews.a)`. The step tells a first pass from a later one by that file being absent, never by a counter it is not given.
- A prompt shared by two launches is one step called twice, its differences passed as keyword arguments of the call: `review(executor=other)`, `review(focus='tests')`. Each launch writes its own numbered file, and a step after them gets both through the result that holds them, `yield triage(reviews=reviews)`.
- A step that earlier replies can make pointless is not called: an `if` in the flow goes past it, and the prompts of the steps after it say what to do when its file is absent. Not calling it is cheaper than launching an executor to report that there is nothing to do.
- Step names are the names of their outputs where possible: step `checks` writes `checks.md`. The run directory then reads as the run: `00-preflight.md`, `01-implement.md`, `02-checks.md`, `03-fix-checks.md`, `04-checks.md`.
- Keep step names unique across executor and human steps, and step names, executor names, group names and branch keys to letters, digits, `_ . -`. Collection parameters take lists, tuples or other iterables, never a lone string. `rb.human(writes=...)` takes one file name.
- A smoke input that takes the shortest path proves the launch, not the flow. Add a second one that reaches the loops and the human steps before the runbook is trusted with real work.
