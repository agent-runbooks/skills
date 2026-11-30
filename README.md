# Agent Runbooks

[![skills.sh](https://skills.sh/b/agent-runbooks/skills)](https://skills.sh/agent-runbooks/skills/agent-runbook-authoring)

A **runbook** lets you give an agent session a procedure to run step by step through subagents. It is an ordinary [Agent Skill](https://agentskills.io) with prompts and a flow you can read and edit, written once for a procedure that repeats and installed like any skill. Code determines what comes next, while the session handles how to carry out each step.

## How it works

The steps are prompt files. The flow is `flow.py`: it declares the steps and calls them from one Python generator, usually a few dozen lines. A copy of the small engine sits next to it, so a finished runbook runs where nothing from this repository is installed.

The orchestrating session launches what `flow.py` prints, waits for the step to finish, and passes the executor's JSON reply back to `flow.py`. It never decides what comes next. Steps hand work to each other through files in a run directory, which keeps the orchestrator's context small. An interrupted run resumes from `state.json`.

One step, and the flow that calls it:

```python
review = rb.step(
    'review',
    executor=reviewer,
    prompt='prompts/02-review.md',
    reads=['implement.md', 'fix.md'],
    writes=['review.md'],
    reply={'findings': int},
)


@rb.flow
def main(ctx):
    yield implement()
    rounds = 0
    while True:
        reviews = yield parallel('reviews', a=review(), b=review(executor=other))
        if reviews.a.findings + reviews.b.findings == 0:
            return end('ready', 'read <run>/implement.md')
        if rounds >= ctx.inputs.maxFixRounds:
            return end('needs_attention', 'read <run>/progress.md')
        yield fix(reviews=reviews)
        rounds += 1
```

A step names its executor by description, such as "the cheapest fast model" or "a model from another vendor". The orchestrating session maps it onto what it can launch: its own subagents, or, with [throng-mcp](https://github.com/agent-runbooks/throng-mcp), Claude Code, Codex or OpenCode, so one run can mix vendors. One run can replace an executor's description at `start`, with no edit of `flow.py`.

For example, here is how a run of [runbook-review-loop](https://github.com/agent-runbooks/gallery/tree/main/skills/runbook-review-loop) with `maxFixRounds` at 1 ends: `flow.py` prints the run as a markdown table, and the orchestrator shows it in the chat. The links open each step's output, here in the test fixture the run was copied into:

| | step | executor | time | result | files |
|---|---|---|---|---|---|
| ✓ | implement | coder | 1:30 | | [00-implement.md](tests/fixtures/20261031-slugify-max-length/00-implement.md) |
| ✓ | review | reviewer | 1:24 | findings: 1 | [01-review.md](tests/fixtures/20261031-slugify-max-length/01-review.md) |
| ✓ | fix | coder | 0:57 | | [02-fix.md](tests/fixtures/20261031-slugify-max-length/02-fix.md) |
| ✓ | review#2 | reviewer | 1:06 | findings: 1 | [03-review.md](tests/fixtures/20261031-slugify-max-length/03-review.md) |
| ✓ | ask-rounds | | 0:32 | more rounds, rounds: 1 | [04-rounds.md](tests/fixtures/20261031-slugify-max-length/04-rounds.md) |
| ✓ | fix#2 | coder | 0:48 | | [05-fix.md](tests/fixtures/20261031-slugify-max-length/05-fix.md) |
| ✓ | review#3 | reviewer | 1:20 | findings: 0 | [06-review.md](tests/fixtures/20261031-slugify-max-length/06-review.md) |

During a run, `flow.py <run> status` prints the same tree as text when you ask for the progress.

The [runbook-viewer](skills/runbook-viewer) page follows a run live, with each step's log and output files. Here it is during the same run: two reviews with a finding each, a question to the human, who opens the second review's finding before answering, and a third review with none. The waits between steps are cut.

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="https://raw.githubusercontent.com/agent-runbooks/.github/main/assets/review-loop-run.png">
  <img src="https://raw.githubusercontent.com/agent-runbooks/.github/main/assets/review-loop-run.gif" alt="A run of runbook-review-loop: the runbook-viewer page opens beside the agent session, the human clicks the second review to read its finding, answers the question, and after the run clicks through the last fix and the first review">
</picture>

Replay this run in your browser on [agent-runbooks.github.io](https://agent-runbooks.github.io/): pick the answer to its question, or kill the session and see a new one pick the run up.

Compared with [Claude Code workflows](https://code.claude.com/docs/en/workflows), [Copilot dynamic workflows](https://docs.github.com/en/copilot/concepts/agents/dynamic-workflows) and code orchestrators such as [LangGraph](https://github.com/langchain-ai/langgraph) or [Mastra](https://mastra.ai):

| | Runbook | Claude Code workflow | Copilot dynamic workflow | Code orchestrator |
|---|---|---|---|---|
| Written | ahead of time, as a skill, for a procedure that repeats | by the agent in the session, for the task at hand; a script can be saved | by the agent in the session, for the task at hand | ahead of time, as an application |
| Reading | prompt files and a step list | JavaScript | JavaScript | an application |
| Install | install the skill | a script in `.claude/workflows/` or a plugin | a Copilot extension or plugin | an application to build and deploy |
| Runs in | any harness that loads skills and launches subagents, its own or through throng-mcp | Claude Code: CLI, Desktop, IDE, `claude -p`, Agent SDK | Copilot CLI, the Copilot app, the Copilot SDK | wherever you deploy it |
| Executors | coding harnesses, any vendor, mixed | Claude subagents | Copilot subagents | models through SDKs, coding harnesses through adapters |
| Branching | computed by `flow.py` | computed by the script | computed by the script | computed by the code, or handed to a model |
| How a step is done | left to the orchestrating model | fixed in the script | fixed in the script | fixed in the code |
| Talking to the human | a question in the session, any time | none mid-run; pause or stop from `/workflows` | checkpoints and questions the script declares | an interrupt in code; a UI from the framework or yours |
| Resume | in any session, from `state.json` | in the same session | from the steps the script journaled | from a checkpointer or storage you configure |

The reasoning behind each row, and where a script fits better, is in [`docs/comparison.md`](docs/comparison.md).

## What is here

| You want to | Go to | You get |
|---|---|---|
| write a runbook for your own procedure | [agent-runbook-authoring](skills/agent-runbook-authoring) | a self-contained runbook that runs where this skill is not installed |
| watch a run | [runbook-viewer](skills/runbook-viewer) | a read-only page on localhost that follows the run live, with each step's log and output files |
| run a ready-made runbook | [agent-runbooks/gallery](https://github.com/agent-runbooks/gallery) | runbooks to install and adapt, starting with [runbook-review-loop](https://github.com/agent-runbooks/gallery/tree/main/skills/runbook-review-loop), whose steps run on the harness's own subagents |

The two skills here stand apart: a runbook needs neither to run, and its own `flow.py` prints the status in the chat.

## Install

You need Python 3.9 or newer, and a harness whose session can launch subagents and learn when they finish.

Two ways in. The **Claude Code plugin** installs both skills as one managed bundle. The **[skills CLI](https://github.com/vercel-labs/skills)** copies the skill files into your project or home directory, for any agent, as files you own and can edit. Pick one, otherwise each skill shows up twice.

<details>
<summary><strong>Claude Code plugin</strong></summary>

```bash
claude plugin marketplace add agent-runbooks/skills
claude plugin install agent-runbooks@agent-runbooks
```

Or from inside a session:

```
/plugin marketplace add agent-runbooks/skills
/plugin install agent-runbooks@agent-runbooks
```

</details>

<details>
<summary><strong>skills CLI: Claude Code, Codex, opencode, Cursor and others</strong></summary>

```bash
npx skills add agent-runbooks/skills
```

It asks which skills to take and which agents to install them on. Non-interactive, into the user directory of one agent:

```bash
npx skills add agent-runbooks/skills --skill agent-runbook-authoring -g -a claude-code -y
```

`npx skills update` pulls later changes.

</details>

<details>
<summary><strong>By hand</strong></summary>

Copy `skills/<name>` into your harness's skills directory: `~/.claude/skills`, `~/.codex/skills`, `~/.config/opencode/skills`.

</details>

## Write your own

A runbook pays off for a procedure that repeats: three or more steps, several executors, run again and again. A task that happens once is a prompt or a workflow script, not a runbook.

Ask the session for a runbook, and [agent-runbook-authoring](skills/agent-runbook-authoring) writes it with you: the prompts, `flow.py`, the execution rules, and a cold read by a fresh subagent that has not seen the skill. A complete sample to read first is [runbook-review-loop](skills/agent-runbook-authoring/references/runbook-review-loop): a coder and a reviewer in a loop with a human step, on the harness's own subagents. It is also [in the gallery](https://github.com/agent-runbooks/gallery/tree/main/skills/runbook-review-loop), ready to install and run.

To change the checks, the models or the project rules of runbook-implement-task, you do not need a new runbook: it takes a [profile file](https://github.com/agent-runbooks/gallery/tree/main/skills/runbook-implement-task#the-profile) per project.

## Compatibility and limits

- The skills load in any harness that reads Agent Skills. Running a runbook takes more: the orchestrating session must launch subagents and learn when they finish.
- The engine computes the transitions. Whether the orchestrator follows the execution rules is still up to the model; `progress.md` and the review checklist make a deviation visible, not impossible.

## What leaves your machine

The skills make no network requests and send no telemetry. The engine, `flow.py` and the viewer run on the Python standard library. A run writes its state, step outputs and logs to `.agent-runbooks/runs/<run-id>/` in your project, and the files stay there until you delete them. The viewer only reads that directory and serves its page on 127.0.0.1.

A runbook's steps run as subagents of your agent session, so the model provider of that session processes them, as it does the rest of the session. A runbook that declares the engine from PyPI has uv download it from pypi.org.

## Who uses it

If you run a runbook or wrote one for your team, start a discussion in [Show and tell](https://github.com/agent-runbooks/skills/discussions/categories/show-and-tell): the procedure in a sentence, the harness that runs it, and a link if it is public. Each discussion there becomes a line here.

## License

[MIT](LICENSE)
