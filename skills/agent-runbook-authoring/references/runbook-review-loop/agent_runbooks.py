"""Engine of a runbook run: state in state.json, a text log in progress.md, next actions on stdout.

A runbook's flow.py declares inputs, executors and the steps they run with this module, writes the flow as one
generator under @rb.flow, and ends with rb.main(). The orchestrator then talks to flow.py:

    flow.py <run> start '<given inputs as JSON>'   new run: creates the directory, prints what to launch
    flow.py <run> reply <call> '<reply JSON>'      a step finished: records the reply, prints what follows
    flow.py <run> answer <call> '<choice>'         the human answered a human step
    flow.py <run> interrupted <call>               a running step's executor is gone: launch it again
    flow.py <run> relaunch <call>                  the human said yes to relaunching a failed side-effect step
    flow.py <run> log '<text>'                     add a line to progress.md
    flow.py <run>                                  nothing new: print what is pending
    flow.py <run> status [--tail N]                print the run's status, or only its last N rows, and change nothing
    flow.py --check                                validate the declarations
    flow.py --executors                            list the executors, and how `start` takes other descriptions

A code step runs inside whichever of these commands reaches it, so a command takes as long as the code it runs.

<call> is the address flow.py printed with the launch or the question, such as main/review#2 or main/review@2.
`answer` takes the human's words as a last argument, and a JSON object in place of the choice when the step
declares reply fields. One argument may be `-` to read it from stdin, for text with quotes in it. `reply` takes two
optional flags before the JSON: `--session <id>`, the id the orchestrator's tool gave the subagent, and
`--new-session`, for a step that was to continue or fork a session and ran as a new subagent instead.
`start` takes `executors` among the inputs: a JSON object of declared executor names, each with its description
for this run.

Source: https://github.com/agent-runbooks/skills/tree/main/skills/agent-runbook-authoring
Each release is tagged agent-runbook-authoring/v<__version__>. Changes to the flow.py API: CHANGELOG.md there.
From 1.4.4 each release is also on PyPI as agent-runbooks. From 2.0.0 this file is agent_runbooks.py, so flow.py
imports agent_runbooks the same way from a copy next to it and from the package.
"""

from __future__ import annotations

__version__ = '2.5.0'

import sys

# Before the other imports, so an older Python stops here with a message and not on a missing name.
if sys.version_info < (3, 9):
    sys.exit(f'agent_runbooks.py needs Python 3.9 or newer; {sys.executable} is {sys.version.split()[0]}')

import copy
import inspect
import io
import json
import os
import re
import shlex
import traceback
import urllib.parse
import weakref
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, TypeVar, get_args

if TYPE_CHECKING:
    from typing import TypeAlias  # 3.10+; annotations are never evaluated at run time

if sys.platform == 'win32':
    import msvcrt
else:
    import fcntl


class FlowError(Exception):
    """A defect of flow.py found while the flow runs: a generator raised, or yielded or passed what it cannot."""


class CommandError(Exception):
    """A refused command, with a message for the orchestrator."""


# ---------- the flow ----------


@dataclass(frozen=True)
class End:
    """What the flow returns to end the run with this status; report is what the human is told to read."""

    status: str
    report: str = ''


# How a failure that no generator handles ends the run.
FAILED_END = End('failed', 'read <run>/progress.md')
NO_REASON = 'no reason given'


def end(status: str, report: str = '') -> End:
    """The run ends with this status. report: what the human reads next, printed at the end."""
    return End(status, report)


class StepFailed(Exception):
    """A failed or blocked call, thrown into the flow at its yield.

    id: the address of the call, or of the generator that raised it. reply: `status`, `reason` and any fields.
    A generator raises it to fail its branch or item: `raise StepFailed('the site is still down')`.
    """

    def __init__(self, reason: str = '', *, id: str = '', reply: dict[str, Any] | None = None) -> None:
        self.id = id
        self.reply: dict[str, Any] = reply if reply is not None else {'status': 'failed', 'reason': reason or NO_REASON}
        super().__init__(self.reason)

    @property
    def status(self) -> str:
        return self.reply.get('status', 'failed')

    @property
    def reason(self) -> str:
        return self.reply.get('reason') or NO_REASON


class Context:
    """What every generator of the flow gets first: `ctx.inputs.<name>` are the run's inputs."""

    def __init__(self, inputs: dict[str, Any]) -> None:
        self.inputs = SimpleNamespace(**copy.deepcopy(inputs))


class CodeContext:
    """What the function of a code step gets first. Every path is absolute.

    inputs: the run's inputs, a copy. run: the run directory. repo: the `repo` input. reads: each name of the step's
    `reads` to its file, None when absent. writes: each name of its `writes` to the file to write. item: the fields of
    the innermost foreach item, a copy, or None outside a foreach. log: the call's own log, which takes its stdout and
    stderr. attempt: 1, then 2 after its owner process was lost. address: the call's address, such as main/tests#2.
    """

    def __init__(
        self,
        *,
        inputs: dict[str, Any],
        run: str,
        reads: dict[str, str | None],
        writes: dict[str, str],
        item: dict[str, Any],
        log: str,
        attempt: int,
        address: str,
    ) -> None:
        self.inputs = SimpleNamespace(**copy.deepcopy(inputs))
        self.run = run
        repo = inputs.get('repo')
        self.repo: str | None = os.path.abspath(repo) if isinstance(repo, str) else None
        self.reads = dict(reads)
        self.writes = dict(writes)
        self.item: SimpleNamespace | None = SimpleNamespace(**copy.deepcopy(item)) if item else None
        self.log = log
        self.attempt = attempt
        self.address = address


@dataclass(frozen=True)
class Call:
    """A step called in the flow: what `yield step(...)` hands the engine. inputs: the keyword arguments."""

    step: Step | HumanStep | CodeStep
    inputs: dict[str, Any]
    executor: Executor | str | None = None
    continue_session: StepResult | None = None
    fork_session: StepResult | None = None


Request: TypeAlias = 'Call | Parallel | Foreach'
Chain: TypeAlias = 'Callable[[Context], Generator[Request, Any, Any]]'
ItemBody: TypeAlias = 'Callable[[Context, SimpleNamespace], Generator[Request, Any, Any]]'
FlowFunction = TypeVar('FlowFunction', bound=Callable[[Context], Generator[Any, Any, End]])
OnItemFailure = Literal['fail', 'skip']

# Keys of the reply JSON beside the fields: a step's reply field cannot take them, nor `choice` a human step's.
RESERVED = ('status', 'reason')
RESERVED_HUMAN = (*RESERVED, 'choice')
# The key of the `start` JSON that holds the run's executor descriptions: no input takes the name.
EXECUTORS_KEY = 'executors'
# Step, group and item names: they are parts of an address, where / # @ [ ] have a meaning.
NAME = re.compile(r'[A-Za-z0-9_.-]+')


@dataclass(frozen=True)
class Parallel:
    """Branches launched together; see parallel()."""

    name: str
    branches: dict[str, Call | Chain]


@dataclass(frozen=True)
class Foreach:
    """A body run for each item of a JSON array; see foreach()."""

    name: str
    over: str
    body: Call | ItemBody
    max_concurrent: int
    max_items: int
    on_item_failure: OnItemFailure


def continue_session(result: StepResult | None, call: Call, /) -> Call:
    """The call, sent into the executor session of an earlier call: `r = yield continue_session(impl, fix())`.

    result: what the yield of that earlier call returned. Both calls have the same executor. The step's message
    goes into that session as a follow-up message, in place of a new subagent. None leaves the call as it is.
    """
    return _in_session('continue_session', result, call)


def fork_session(result: StepResult | None, call: Call, /) -> Call:
    """The call, launched in a fork of the executor session of an earlier call: a new session that starts with a
    copy of that one, so several calls can fork one session at once. result: as for continue_session()."""
    return _in_session('fork_session', result, call)


def _in_session(way: Literal['continue_session', 'fork_session'], result: Any, call: Any) -> Call:
    if not isinstance(call, Call) or not isinstance(call.step, Step):
        raise FlowError(f'{way}(): the second argument is {call!r}, not a call of a step declared with rb.step')
    if result is None:
        return call
    if call.continue_session is not None or call.fork_session is not None:
        raise FlowError(f'{way}(): the call of step `{call.step.name}` already continues or forks a session')
    return replace(call, **{way: result})


def parallel(name: str, /, **branches: Call | Chain) -> Parallel:
    """Launch the branches together: `r = yield parallel('reviews', a=review_a(), b=chain)`.

    A branch is a step call, or a generator function (ctx) whose return value is the branch's result. The yield
    returns once every branch is done, with one attribute per branch key.
    """
    where = f'parallel({name!r})'
    _check_name(name, where)
    if not branches:
        raise FlowError(f'{where} has no branches')
    for key, branch in branches.items():
        _check_name(key, f'{where}: branch {key!r}')
        if not isinstance(branch, Call) and not inspect.isgeneratorfunction(branch):
            raise FlowError(f'{where}: branch {key!r} is {branch!r}, neither a step call nor a generator function')
    return Parallel(name, dict(branches))


def foreach(
    name: str,
    /,
    *,
    over: str,
    body: Call | ItemBody,
    max_concurrent: int = 4,
    max_items: int = 50,
    on_item_failure: OnItemFailure = 'fail',
) -> Foreach:
    """Run body for each item of the JSON array in the file `over`: `done = yield foreach('migrate', ...)`.

    over: a file name, resolved as `reads` are, or the path of a result's file. Each item is an object with a
    unique `key` of letters, digits, _ . -; more than max_items fail the foreach. body: a generator function
    (ctx, item) whose return value is the item's reply, or a step call. At most max_concurrent items run at once.
    on_item_failure: 'fail' starts no new item after a failed one and fails the foreach once the running ones
    end; 'skip' keeps the failure as the item's outcome and goes on. The yield returns once every item has ended,
    with `items`: key, status, reply and reason of each, in the order of the file.
    """
    where = f'foreach({name!r})'
    _check_name(name, where)
    if not isinstance(over, str) or not over:
        raise FlowError(f'{where}: over is {over!r}, not a file name')
    if not isinstance(body, Call) and not inspect.isgeneratorfunction(body):
        raise FlowError(f'{where}: body is {body!r}, neither a step call nor a generator function')
    for parameter, value in (('max_concurrent', max_concurrent), ('max_items', max_items)):
        if not _is_of_type(value, int) or value < 1:
            raise FlowError(f'{where}: {parameter} is {value!r}, not a whole number from 1')
    if on_item_failure not in get_args(OnItemFailure):
        raise FlowError(
            f'{where}: on_item_failure is {on_item_failure!r}, not one of {", ".join(get_args(OnItemFailure))}'
        )
    return Foreach(name, over, body, max_concurrent, max_items, on_item_failure)


def _check_name(name: Any, where: str) -> None:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise FlowError(f'{where}: the name must be letters, digits, _ . -')


# The results a yield returns. Their attributes are the flow's to read, and nothing of the engine's is among them:
# the address and the files of a result are kept apart, read through address() and files().


class StepResult(SimpleNamespace):
    """A done call: the reply's fields as attributes, and `choice` for a human step."""


class ParallelResult(SimpleNamespace):
    """A done parallel: one attribute per branch key."""


class ForeachResult(SimpleNamespace):
    """A done foreach: `items` in the order of the file. Its files hold its index."""

    items: list[ItemResult]


class ItemResult(SimpleNamespace):
    """One item of a foreach: key, status ('done', 'failed', 'cancelled' or 'not_started'), reply, reason."""

    key: str
    status: str
    reply: Any
    reason: str | None


Result: TypeAlias = 'StepResult | ParallelResult | ForeachResult | ItemResult'
RESULTS = (StepResult, ParallelResult, ForeachResult, ItemResult)


@dataclass(frozen=True)
class Origin:
    """What the engine knows of a result beside its attributes: the call's address and what it wrote."""

    address: str
    files: dict[str, str]


# By id() of the result: an attribute of any name stays the flow's. A result's finalizer drops its entry.
_ORIGINS: dict[int, Origin] = {}
R = TypeVar('R', bound=SimpleNamespace)


def _result(cls: type[R], attributes: dict[str, Any], address: str, files: dict[str, str] | None = None) -> R:
    result = cls(**attributes)
    _ORIGINS[id(result)] = Origin(address, dict(files or {}))
    weakref.finalize(result, _ORIGINS.pop, id(result), None)
    return result


def _origin(result: Any, function: str) -> Origin:
    origin = _ORIGINS.get(id(result)) if isinstance(result, RESULTS) else None
    if origin is None:
        raise TypeError(f'{function}() takes what a yield returned or an item of a foreach, got {result!r}')
    return origin


def files(result: Result) -> dict[str, str]:
    """The files of a result, name to path: what a step's launch wrote, what the human's words went to, the index
    of a foreach, the files of an item's latest done launches. Empty for a parallel."""
    return dict(_origin(result, 'files').files)


def address(result: Result) -> str:
    """The address of the call a result is from, such as main/review#2 or main/sites[a]."""
    return _origin(result, 'address').address


# ---------- declarations ----------


@dataclass(frozen=True)
class Executor:
    """An executor declared with Runbook.executor; steps and calls refer to it by this value."""

    name: str
    description: str


@dataclass(eq=False)
class Step:
    """A step an executor runs. Fields mirror the parameters of Runbook.step. Calling it is a call for the flow."""

    name: str
    executor: Executor | None
    prompt: str
    inputs: list[str | tuple[str, Any]] = field(default_factory=list)
    reply: dict[str, Any] = field(default_factory=dict)
    reads: list[str] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)
    side_effects: str | None = None

    def __call__(self, *, executor: Executor | str | None = None, **inputs: Any) -> Call:
        """A launch of this step. executor: another executor for this call, or the name of a declared one, such as
        one a run input picks. inputs: more lines of its message."""
        return Call(self, inputs, executor)


@dataclass(eq=False)
class HumanStep:
    """A question to the human. Fields mirror the parameters of Runbook.human. Calling it is a call for the flow."""

    name: str
    question: str
    choices: list[str] = field(default_factory=list)
    reply: dict[str, Any] = field(default_factory=dict)
    writes: str | None = None

    def __call__(self) -> Call:
        return Call(self, {})

    def match(self, answer: str) -> str | None:
        """The declared choice this answer names, or the answer itself when the step takes free text."""
        if not self.choices:
            return answer
        for choice in self.choices:
            if choice.lower() == answer.strip().lower():
                return choice
        return None


@dataclass(eq=False)
class CodeStep:
    """A step flow.py runs itself. Fields mirror the parameters of Runbook.code. Calling it is a call for the flow."""

    name: str
    run: Callable[..., dict[str, Any]]
    reply: dict[str, Any] = field(default_factory=dict)
    reads: list[str] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)
    side_effects: str | None = None

    def __call__(self, **inputs: Any) -> Call:
        """A run of this step. inputs: the keyword arguments its function is called with."""
        return Call(self, inputs)


AnyStep: TypeAlias = 'Step | HumanStep | CodeStep'
WORKING_TREE = 'working tree'
CODE_LOG = '{step}.code.log'


def _writes(step: AnyStep) -> list[str]:
    if isinstance(step, HumanStep):
        return [step.writes] if step.writes else []
    return step.writes


# ---------- run state ----------

FORMAT = 2
Kind = Literal['step', 'human', 'code', 'parallel', 'foreach', 'item']
CallStatus = Literal['running', 'waiting', 'done', 'failed', 'blocked', 'cancelled', 'interrupted']
OPEN: tuple[CallStatus, ...] = ('running', 'waiting')
REPLY_STATUSES = ('done', 'failed', 'blocked')
# Records that run a step, as against the records of groups and items.
LAUNCH_KINDS = ('step', 'human', 'code')
NOTE_RELAUNCHED = "relaunched on the human's yes"
# A side-effect step whose question its group's failure dropped: never relaunched, the question withdrawn.
NOTE_CANCELLED = 'cancelled with its group'
# A code call whose process ended without saving its result: the next command closes it with this note.
NOTE_OWNER_LOST = 'owner process lost'
LOST_TWICE = 'the owner process disappeared without saving a result twice'
# How many times an executor is asked to correct a reply that did not pass the check before the step is failed.
CORRECTIONS = 1


TIME_FORMAT = '%Y-%m-%dT%H:%M:%SZ'


def utc_now() -> str:
    """The current time as state.json records it: UTC, ISO 8601 to the second, `Z` suffix."""
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


LAUNCH_KEYS = ('executor', 'reply', 'note', 'answer', 'inputs', 'files_in', 'files', 'schema', 'writes')
SESSION_KEYS = ('continue_session', 'fork_session', 'session', 'new_session', 'session_gone', 'session_id')
KIND_KEYS: dict[str, tuple[str, ...]] = {
    'step': (*LAUNCH_KEYS, *SESSION_KEYS),
    'human': LAUNCH_KEYS,
    'code': ('reply', 'note', 'inputs', 'files_in', 'files', 'schema', 'writes', 'pid', 'log'),
    'parallel': ('branches',),
    'foreach': ('over', 'items', 'index', 'problem'),
    'item': ('fields', 'reply', 'reason', 'files'),
}


@dataclass(eq=False)
class CallRecord:
    """One attempt of a call in state.json, at the address the flow yields it at; an interruption or a relaunch
    opens the next attempt of the same address, and only the latest one is open.

    A launch (kind step or human) holds the contract its executor was given: executor, inputs (the call's own),
    files_in (name to the path it was told, None for absent), writes and the reply schema. invalid_replies: what the
    orchestrator passed that did not pass the check, as {'reply': raw, 'problem': ...}. A code call holds the same
    contract minus the executor, plus the pid of the process that runs it and the path of its log. A parallel records
    how each branch ended; a foreach the file it read, its items frozen when reached, its index, or the problem with
    the file; an item its fields and its outcome: reply (the body's return value), reason and files.

    A step also holds its executor session, each call named by its label. continue_session, fork_session: the call
    the flow named. session: the launch that opened the session this step continues, None for a new subagent and
    for a fork, which open their own. new_session: it was to continue or fork a session and ran as a new subagent.
    session_gone: the session this launch opened takes no more follow-ups. session_id: the id the orchestrator's
    tool gave the session this launch opened.
    """

    id: str
    kind: Kind
    step: str
    status: CallStatus
    attempt: int = 1
    executor: str | None = None
    reply: Any = None
    note: str | None = None
    answer: str | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    files_in: dict[str, str | None] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    schema: dict[str, Any] | None = None
    writes: dict[str, str] = field(default_factory=dict)
    branches: dict[str, str] | None = None
    over: str | None = None
    items: list[dict[str, Any]] | None = None
    index: str | None = None
    problem: str | None = None
    fields: dict[str, Any] | None = None
    reason: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    invalid_replies: list[dict[str, str]] = field(default_factory=list)
    continue_session: str | None = None
    fork_session: str | None = None
    session: str | None = None
    new_session: bool = False
    session_gone: bool = False
    session_id: str | None = None
    pid: int | None = None
    log: str | None = None
    # The record's place in state.json, which numbers its files. Not saved.
    position: int = -1

    @property
    def label(self) -> str:
        """The address with the attempt, as commands take it: main/review, then main/review@2."""
        return self.id if self.attempt == 1 else f'{self.id}@{self.attempt}'

    def close(self, status: CallStatus) -> None:
        """Moves the record to status, stamping ended_at if it leaves an open status."""
        if self.status in OPEN and status not in OPEN:
            self.ended_at = utc_now()
        self.status = status

    def to_json(self) -> dict[str, Any]:
        keys = ('id', 'attempt', 'kind', 'step', 'status', *KIND_KEYS[self.kind], 'started_at', 'ended_at')
        data = {key: getattr(self, key) for key in keys}
        if self.kind == 'step':
            data['invalid_replies'] = self.invalid_replies
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> CallRecord:
        if data.get('kind') not in KIND_KEYS or data.get('status') not in get_args(CallStatus):
            raise CommandError(
                f'state.json: call {data.get("id")!r} has kind {data.get("kind")!r} and status {data.get("status")!r}'
            )
        known = (
            'id',
            'attempt',
            'kind',
            'step',
            'status',
            *KIND_KEYS[data['kind']],
            'started_at',
            'ended_at',
            'invalid_replies',
        )
        return cls(**{key: data[key] for key in known if key in data})


@dataclass
class RunState:
    """The contents of <run>/state.json. status is 'running', 'waiting_for_human' or the end status."""

    runbook: str
    status: str
    inputs: dict[str, Any]
    calls: list[CallRecord]
    # The descriptions `start` was given, by executor name: they stand in for the declared ones through the run.
    executors: dict[str, str] = field(default_factory=dict)

    @staticmethod
    def path(run_dir: str) -> str:
        return os.path.join(run_dir, 'state.json')

    @classmethod
    def load(cls, run_dir: str) -> RunState:
        path = cls.path(run_dir)
        if not os.path.exists(path):
            raise CommandError(f'{path}: not found')
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        if data.get('format') != FORMAT:
            raise CommandError(
                f'{path} is format {data.get("format", 1)}, and agent_runbooks.py {__version__} reads format {FORMAT}. '
                'A run of another engine version does not load: start a new run.'
            )
        # The state.json of an engine before 2.5.0 has no such key.
        executors = {name: given['description'] for name, given in data.get('executors', {}).items()}
        state = cls(
            runbook=data['runbook'], status=data['status'], inputs=data['inputs'], calls=[], executors=executors
        )
        for record in data['calls']:
            state.append(CallRecord.from_json(record))
        return state

    def serialize(self) -> str:
        """The file's text. A value that is not JSON is a defect of the flow, found before anything is written."""
        data = dict(
            format=FORMAT,
            runbook=self.runbook,
            status=self.status,
            inputs=self.inputs,
            executors={name: {'description': description} for name, description in self.executors.items()},
            calls=[c.to_json() for c in self.calls],
        )
        try:
            return json.dumps(data, ensure_ascii=False, indent=2)
        except (TypeError, ValueError) as e:
            raise FlowError(f'state.json cannot hold what the flow gave: {e}') from e

    def save(self, run_dir: str, text: str | None = None) -> None:
        text = self.serialize() if text is None else text
        path = self.path(run_dir)
        with open(path + '.tmp', 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(path + '.tmp', path)

    def append(self, record: CallRecord) -> None:
        record.position = len(self.calls)
        self.calls.append(record)

    def find(self, label: str) -> CallRecord:
        """The attempt a command names; refused unless it is the latest attempt of its address."""
        match = re.fullmatch(r'(.*)@([0-9]+)', label)
        address, attempt = (match.group(1), int(match.group(2))) if match else (label, 1)
        named = latest = None
        for record in self.calls:
            if record.id == address:
                latest = record
                if record.attempt == attempt:
                    named = record
        if named is None or latest is None:
            raise CommandError(f'no call {label} in state.json')
        if named is not latest:
            raise CommandError(
                f'call {label} is a closed attempt ({named.status}); the latest attempt is {latest.label}'
            )
        return named


def _ran_as(executor: str | None) -> str:
    return f'as executor `{executor}`' if executor else 'with no executor'


def _by_label(calls: list[CallRecord]) -> dict[str, CallRecord]:
    return {record.label: record for record in calls}


def _session_root(record: CallRecord, labels: dict[str, CallRecord]) -> str | None:
    """The label of the launch that opened the session a step was to continue or fork, also when the step ran as a
    new subagent instead. None for a step that was asked for neither."""
    target = record.continue_session or record.fork_session
    return None if target is None else labels[target].session or target


class RunLock:
    """<run>/state.lock, held by a command from loading state.json to saving it, and released while a code step runs.

    The descriptor is not inherited by child processes, and the lock is released by an explicit unlock.
    """

    def __init__(self, run_dir: str) -> None:
        self.run_dir = run_dir
        self.fd: int | None = None

    def acquire(self) -> None:
        try:
            fd = os.open(os.path.join(self.run_dir, 'state.lock'), os.O_RDWR | os.O_CREAT, 0o644)
        except FileNotFoundError:
            raise CommandError(f'{RunState.path(self.run_dir)}: not found') from None
        if sys.platform == 'win32':
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    pass  # LK_LOCK gives up after ten seconds of trying
        else:
            fcntl.flock(fd, fcntl.LOCK_EX)
        self.fd = fd

    def release(self) -> None:
        """Unlocks and closes; nothing when not held."""
        fd, self.fd = self.fd, None
        if fd is None:
            return
        if sys.platform == 'win32':
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _owner_gone(pid: int | None) -> bool:
    """Whether the process that runs a code call is gone. This process runs one only between saving it as running
    and saving its result, so its own pid on a running record is from an earlier command."""
    return pid is None or pid <= 0 or pid == os.getpid() or not _alive(pid)


def _alive(pid: int) -> bool:
    """Whether a process with this pid exists. A zombie counts as alive."""
    if sys.platform == 'win32':
        import ctypes

        # use_last_error keeps the error of OpenProcess from being overwritten by ctypes' own calls.
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists
        try:
            code = ctypes.c_ulong()
            return not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class RunFiles:
    """Files in a run directory: a record writes <run>/<NN>-<name>, NN being its place in state.json."""

    def __init__(self, run_dir: str) -> None:
        self.run_dir = run_dir

    def path(self, record: CallRecord, name: str) -> str:
        return os.path.join(self.run_dir, f'{record.position:02d}-{name}')

    def index_path(self, record: CallRecord) -> str:
        return self.path(record, f'{record.step}.index.json')

    def schema_path(self, record: CallRecord) -> str:
        """Where the JSON schema of this attempt's reply is written for its executor: <run>/schemas/<NN>-<step>.json."""
        return os.path.join(self.run_dir, 'schemas', f'{record.position:02d}-{record.step}.json')


class ProgressLog:
    """<run>/progress.md: the inputs, then one line per event, first the executor descriptions `start` was given.
    Append-only."""

    def __init__(self, run_dir: str) -> None:
        self.run_dir = run_dir
        self.path = os.path.join(run_dir, 'progress.md')

    def create(self, runbook: str, inputs: dict[str, Any], executors: dict[str, str]) -> None:
        values = ''.join(
            f'- {k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}\n' for k, v in inputs.items()
        )
        # Log lines and not a part of the header: runbook-viewer finds `## Log` by counting the inputs.
        given = ''.join(f'- start: executor `{name}`: {description}\n' for name, description in executors.items())
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write(
                f'# Run {os.path.basename(self.run_dir)}\n\n'
                f'Runbook `{runbook}`. State in `state.json`. Inputs:\n\n'
                f'{values}\n## Log\n\n{given}'
            )

    def append(self, line: str) -> None:
        with open(self.path, 'a', encoding='utf-8') as f:
            f.write(f'- {line}\n')


# ---------- replay ----------


class Frame:
    """A generator of the flow being driven: its address, the files its own done calls wrote, and its parent.

    A file name resolves in the frame's own history, then in its ancestors' as they stood when they yielded the
    group, never in a sibling's or a child's. item: the fields of the innermost foreach item, for launch messages.
    """

    def __init__(self, path: str, parent: Frame | None, item: dict[str, Any]) -> None:
        self.path = path
        self.parent = parent
        self.item = item
        self.files: dict[str, str] = {}
        self.counts: dict[str, int] = {}
        self.last: str | None = None

    def address(self, name: str) -> str:
        """The address of the next yield of this name: main/review, then main/review#2."""
        n = self.counts[name] = self.counts.get(name, 0) + 1
        self.last = f'{self.path}/{name}' + (f'#{n}' if n > 1 else '')
        return self.last

    def resolve(self, name: str) -> str | None:
        frame: Frame | None = self
        while frame is not None:
            if name in frame.files:
                return frame.files[name]
            frame = frame.parent
        return None

    def names(self) -> set[str]:
        frame, names = self, set()
        while frame is not None:
            names |= frame.files.keys()
            frame = frame.parent
        return names


@dataclass
class Proposal:
    """A record a replay would open, with what its launch message or question needs."""

    record: CallRecord
    item: dict[str, Any] = field(default_factory=dict)
    question: str = ''
    # For a code call: the call as the flow yielded it, whose keyword arguments its function gets.
    call: Call | None = None


@dataclass
class Returned:
    value: Any


@dataclass
class Raised:
    error: StepFailed


@dataclass
class Pending:
    """Where a generator stopped: launches and questions to open, and the open records it waits on.

    groups: open parallel, foreach and item records on the way, cancelled with the group that cuts them.
    """

    proposals: list[Proposal] = field(default_factory=list)
    running: list[CallRecord] = field(default_factory=list)
    humans: list[CallRecord] = field(default_factory=list)
    asks: list[CallRecord] = field(default_factory=list)
    groups: list[CallRecord] = field(default_factory=list)

    def add(self, other: Pending) -> None:
        self.proposals += other.proposals
        self.running += other.running
        self.humans += other.humans
        self.asks += other.asks
        self.groups += other.groups


Outcome: TypeAlias = 'Returned | Raised | Pending'


@dataclass
class Update:
    """A record a replay would close, or a closed one it notes. index: the rows of a foreach's index file to write."""

    record: CallRecord
    status: CallStatus
    changes: dict[str, Any] = field(default_factory=dict)
    index: list[dict[str, Any]] | None = None


@dataclass
class Ending:
    """The run has ended; why goes into the end line and the log, scope resolves the report's files."""

    end: End
    why: str
    scope: Frame | None


@dataclass
class Plan:
    """What one replay leaves to do: records to open and to close, what is open, or the end of the run.

    proposals: the group and item records the replay opened, in the order of their places, then the launches and
    questions.
    """

    proposals: list[Proposal] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    running: list[CallRecord] = field(default_factory=list)
    humans: list[CallRecord] = field(default_factory=list)
    asks: list[CallRecord] = field(default_factory=list)
    ending: Ending | None = None

    @property
    def idle(self) -> bool:
        return not (self.proposals or self.running or self.humans or self.asks)


class Replay:
    """Runs the flow from the top against the recorded calls. It appends nothing to the state, but it numbers
    what it proposes.

    At each yield the call is looked up by its address: a done record returns its result, a failed or blocked
    one throws StepFailed, an open one stops that generator, and no record proposes one. A group drives its
    branches or items as nested generators. A branch or item that does not handle a StepFailed fails its group:
    the group drops the launches and questions its others propose, waits for the launches already running,
    closes the rest as cancelled, and throws the StepFailed into the generator that yielded it.

    A group or an item record the replay proposes takes its place in state.json at once, after the recorded calls
    and the records proposed before it, and is indexed as if recorded: what is inside it is driven in the same
    pass, and its index file has a path. Launches take the places after them when the command commits them.

    The flow gets copies of the recorded JSON: inputs, replies, items' fields and results. What it changes in them
    stays out of state.json.
    """

    def __init__(self, rb: Runbook, state: RunState, run_dir: str) -> None:
        self.rb = rb
        self.run_dir = run_dir
        self.files = RunFiles(run_dir)
        self.ctx = Context(state.inputs)
        self.latest: dict[str, CallRecord] = {}
        self.attempts: dict[tuple[str, int], CallRecord] = {}
        self.under: dict[str, list[CallRecord]] = {}
        self.labels = _by_label(state.calls)
        for record in state.calls:
            self._index(record)
        self.base = len(state.calls)
        self.opened: list[Proposal] = []
        self.updates: list[Update] = []
        self._updated: set[int] = set()
        # The rows of the index files this replay's updates write, by path: on disk only once the command commits.
        self.indexes: dict[str, list[dict[str, Any]]] = {}
        # What an open parallel records if a failing group cancels it, by id() of its record: how its branches stand.
        self.cut: dict[int, dict[str, Any]] = {}

    def run(self) -> Plan:
        top = Frame('main', None, {})
        flow = self.rb.flow_fn
        assert flow is not None
        outcome = self._drive(flow, (self.ctx,), top)
        plan = Plan(proposals=list(self.opened), updates=self.updates)
        if isinstance(outcome, Pending):
            plan.proposals += outcome.proposals
            plan.running = outcome.running
            plan.humans, plan.asks = outcome.humans, outcome.asks
        elif isinstance(outcome, Raised):
            error = outcome.error
            plan.ending = Ending(FAILED_END, f'`{error.id}` {error.status}: {error.reason}', top)
        elif isinstance(outcome.value, End):
            plan.ending = Ending(outcome.value, f'after `{top.last}`' if top.last else 'before any call', top)
        else:
            raise FlowError(f'the flow returned {outcome.value!r}; it ends with `return end(<status>, <report>)`')
        return plan

    def check_sessions(self, proposals: list[Proposal]) -> None:
        """Stops a flow that puts two calls into one session at once. A continuation has its session to itself
        while it runs. A fork needs the session it copies only at launch, so forks of one session launch together,
        and a fork that still runs holds nothing."""
        new = [p.record for p in proposals if p.record.kind == 'step' and (p.record.session or p.record.fork_session)]
        if not new:
            return
        users: dict[str, list[CallRecord]] = {}
        for record in (*(r for r in self.latest.values() if r.status == 'running' and r.session), *new):
            root = None if record.new_session else _session_root(record, self.labels)
            if root is not None:
                users.setdefault(root, []).append(record)
        fresh = {id(record) for record in new}
        for root, records in users.items():
            continuing = next((r for r in records if r.session), None)
            if continuing is None or len(records) < 2 or not any(id(r) in fresh for r in records):
                continue
            other = next(r for r in records if r is not continuing)
            raise FlowError(
                f'`{continuing.label}` continues the session of `{root}` while `{other.label}` '
                f'{"continues" if other.session else "forks"} it: one session runs one call at a time'
            )

    def _index(self, record: CallRecord) -> None:
        self.latest[record.id] = record
        self.attempts[(record.id, record.attempt)] = record
        for i, char in enumerate(record.id):
            if char in '/[':
                self.under.setdefault(record.id[:i], []).append(record)

    def _open(self, record: CallRecord) -> None:
        """Proposes a group or an item record, numbered and indexed so that what is inside it resolves now."""
        record.position = self.base + len(self.opened)
        self.opened.append(Proposal(record))
        self._index(record)

    def _update(
        self, record: CallRecord, status: CallStatus, index: list[dict[str, Any]] | None = None, **changes: Any
    ) -> None:
        if record.status in OPEN and id(record) not in self._updated:
            self._updated.add(id(record))
            self.updates.append(Update(record, status, changes, index))
            if index is not None:
                self.indexes[self.files.index_path(record)] = index

    def _cancel_ask(self, record: CallRecord) -> None:
        """Notes a side-effect step whose question a failing group drops, though the record is closed."""
        if record.note != NOTE_CANCELLED and id(record) not in self._updated:
            self._updated.add(id(record))
            self.updates.append(Update(record, record.status, {'note': NOTE_CANCELLED}))

    def _expect(self, record: CallRecord, kind: Kind, name: str) -> None:
        if (record.kind, record.step) != (kind, name):
            raise CommandError(
                f'`{record.id}` is recorded as {record.kind} `{record.step}`, and the flow yields {kind} `{name}` there: '
                'flow.py changed under this run. Start a new run.'
            )

    def _drive(self, function: Callable[..., Any], args: tuple[Any, ...], frame: Frame) -> Outcome:
        """Runs one generator from its start, sending each yield's result in, until it returns, raises or stops."""
        try:
            generator = function(*args)
        except Exception as e:
            raise _flow_error(frame.path, e) from e
        if not inspect.isgenerator(generator):
            raise FlowError(f'`{frame.path}`: {getattr(function, "__name__", function)} is not a generator function')
        outcome: Returned | Raised = Returned(None)
        while True:
            try:
                if isinstance(outcome, Raised):
                    request = generator.throw(outcome.error)
                else:
                    request = generator.send(outcome.value)
            except StopIteration as stop:
                return Returned(stop.value)
            except StepFailed as e:
                e.id = e.id or frame.path
                return Raised(e)
            except FlowError:
                raise
            except Exception as e:
                raise _flow_error(frame.path, e) from e
            result = self._yielded(request, frame)
            if isinstance(result, Pending):
                return result
            outcome = result

    def _yielded(self, request: Any, frame: Frame) -> Outcome:
        if isinstance(request, Call):
            return self._call(request, frame.address(request.step.name), frame)
        if isinstance(request, Parallel):
            return self._parallel(request, frame.address(request.name), frame)
        if isinstance(request, Foreach):
            return self._foreach(request, frame.address(request.name), frame)
        if isinstance(request, (Step, HumanStep, CodeStep)):
            raise FlowError(f'`{frame.path}` yields step `{request.name}` without calling it: yield {request.name}()')
        raise FlowError(f'`{frame.path}` yields {request!r}: a flow yields a step call, parallel(...) or foreach(...)')

    # ---------- calls ----------

    def _call(self, call: Call, address: str, frame: Frame) -> Outcome:
        step = call.step
        kind: Kind = 'human' if isinstance(step, HumanStep) else 'code' if isinstance(step, CodeStep) else 'step'
        record = self.latest.get(address)
        if record is None:
            return Pending(proposals=[self._propose(call, address, frame, 1)])
        self._expect(record, kind, step.name)
        if record.status == 'running' and kind == 'code' and _owner_gone(record.pid):
            return self._lost(call, record, frame)
        if record.status == 'running':
            return Pending(running=[record])
        if record.status == 'waiting':
            return Pending(humans=[record])
        if record.status == 'cancelled':
            return Pending()
        if record.status == 'done':
            frame.files.update(record.files)
            return Returned(_result(StepResult, copy.deepcopy(record.reply), address, record.files))
        side_effects = not isinstance(step, HumanStep) and step.side_effects
        if record.note == NOTE_RELAUNCHED or (record.status == 'interrupted' and not side_effects):
            return Pending(proposals=[self._propose(call, address, frame, record.attempt + 1)])
        if side_effects:
            return Pending(asks=[record])
        return Raised(StepFailed(id=address, reply={'status': record.status, **copy.deepcopy(record.reply or {})}))

    def _lost(self, call: Call, record: CallRecord, frame: Frame) -> Outcome:
        """A running code call whose process is gone: closed interrupted, then the next attempt or the human's question,
        as an interruption. Lost twice in a row, it is closed failed instead."""
        side_effects = isinstance(call.step, CodeStep) and call.step.side_effects
        previous = self.attempts.get((record.id, record.attempt - 1))
        if previous is not None and previous.note == NOTE_OWNER_LOST:
            self._update(record, 'failed', reply={'reason': LOST_TWICE})
            if side_effects:
                return Pending(asks=[record])
            return Raised(StepFailed(id=record.id, reply={'status': 'failed', 'reason': LOST_TWICE}))
        self._update(record, 'interrupted', note=NOTE_OWNER_LOST)
        if side_effects:
            return Pending(asks=[record])
        return Pending(proposals=[self._propose(call, record.id, frame, record.attempt + 1)])

    def _propose(self, call: Call, address: str, frame: Frame, attempt: int) -> Proposal:
        step = call.step
        if isinstance(step, HumanStep):
            record = CallRecord(id=address, attempt=attempt, kind='human', step=step.name, status='waiting')
            return Proposal(record, question=self.substitute(step.question, frame))
        inputs: dict[str, Any] = {}
        passed: dict[str, str | None] = {}
        for key, value in call.inputs.items():
            _pass(address, key, value, inputs, passed)
        files_in: dict[str, str | None] = {}
        for name in step.reads:
            if name != WORKING_TREE:
                files_in[name] = frame.resolve(name) if self.rb.is_output(name) else os.path.join(self.run_dir, name)
        if isinstance(step, CodeStep):
            record = CallRecord(
                id=address,
                attempt=attempt,
                kind='code',
                step=step.name,
                status='running',
                inputs=inputs,
                files_in={**files_in, **passed},
                schema=reply_schema(step.reply),
            )
            return Proposal(record, item=frame.item, call=call)
        executor = step.executor
        if call.executor is not None:
            executor = self.rb.find_executor(call.executor)
            if executor is None:
                raise FlowError(f'`{address}`: executor {call.executor!r} is not declared in this flow.py')
        record = CallRecord(
            id=address,
            attempt=attempt,
            kind='step',
            step=step.name,
            status='running',
            executor=executor.name if executor else None,
            inputs=inputs,
            files_in={**files_in, **passed},
            schema=reply_schema(step.reply),
        )
        self._session(call, record)
        return Proposal(record, item=frame.item)

    def _session(self, call: Call, record: CallRecord) -> None:
        """Records the session a call continues or forks: the one of the launch that opened it, which the call its
        flow names may itself have continued. A session that could not be continued takes no more messages, so a call
        that was to continue it is a new launch."""
        if call.continue_session is None and call.fork_session is None:
            return
        way = 'fork_session' if call.continue_session is None else 'continue_session'
        value = call.fork_session if call.continue_session is None else call.continue_session
        origin = _ORIGINS.get(id(value)) if isinstance(value, StepResult) else None
        target = self.latest.get(origin.address) if origin is not None else None
        if target is None or target.kind != 'step':
            raise FlowError(
                f'`{record.id}`: {way}() got {value!r}, not the result of an earlier call of a step declared with '
                'rb.step: only such a call has a session'
            )
        if target.executor != record.executor:
            raise FlowError(
                f'`{record.id}`: {way}() names `{target.label}`, which ran {_ran_as(target.executor)}, and the call '
                f'runs {_ran_as(record.executor)}: a session belongs to one executor'
            )
        setattr(record, way, target.label)
        root = self.labels[target.session or target.label]
        if way == 'continue_session':
            record.new_session = root.session_gone
            record.session = None if root.session_gone else root.label

    def substitute(self, text: str, frame: Frame | None) -> str:
        """<run>/<name> becomes the file of that name in the frame's scope; any other <run> the run directory."""
        if frame is not None:
            for name in sorted(frame.names(), key=len, reverse=True):
                text = text.replace(f'<run>/{name}', frame.resolve(name) or '')
        return text.replace('<run>', self.run_dir)

    # ---------- groups ----------

    def _parallel(self, group: Parallel, address: str, frame: Frame) -> Outcome:
        record = self.latest.get(address)
        if record is None:
            record = CallRecord(id=address, kind='parallel', step=group.name, status='running')
            self._open(record)
        self._expect(record, 'parallel', group.name)
        outcomes: dict[str, Outcome] = {}
        for key, branch in group.branches.items():
            branch_frame = Frame(f'{address}/{key}', frame, frame.item)
            if isinstance(branch, Call):
                outcomes[key] = self._call(branch, branch_frame.path, branch_frame)
            else:
                outcomes[key] = self._drive(branch, (self.ctx,), branch_frame)
        failure = next((o.error for o in outcomes.values() if isinstance(o, Raised)), None)
        pending = Pending(groups=[record])
        for outcome in outcomes.values():
            if isinstance(outcome, Pending):
                pending.add(outcome)
        if failure is not None:
            branches = {key: _branch_status(outcome) for key, outcome in outcomes.items()}
            return self._fail(record, failure, pending, branches=branches)
        if any(isinstance(outcome, Pending) for outcome in outcomes.values()):
            self.cut[id(record)] = {'branches': {key: _branch_status(outcome) for key, outcome in outcomes.items()}}
            return pending
        self._update(record, 'done', branches={key: 'done' for key in outcomes})
        results = {key: outcome.value for key, outcome in outcomes.items() if isinstance(outcome, Returned)}
        return Returned(_result(ParallelResult, results, address))

    def _foreach(self, group: Foreach, address: str, frame: Frame) -> Outcome:
        record = self.latest.get(address)
        if record is None:
            if os.path.isabs(group.over) or not self.rb.is_output(group.over):
                path: str | None = os.path.join(self.run_dir, group.over)
            else:
                path = frame.resolve(group.over)
            items, problem = _read_items(path, group, self.indexes)
            record = CallRecord(
                id=address, kind='foreach', step=group.name, status='running', over=path, items=items, problem=problem
            )
            self._open(record)
        self._expect(record, 'foreach', group.name)
        index_name = f'{group.name}.index'
        if record.problem is not None:
            self._update(record, 'failed', index=[])
            frame.files[index_name] = self.files.index_path(record)
            return Raised(StepFailed(id=address, reply={'status': 'failed', 'reason': record.problem}))
        items = record.items or []
        batch: list[tuple[dict[str, Any], CallRecord]] = []
        for item in items:
            item_record = self.latest.get(f'{address}[{item["key"]}]')
            if item_record is None:
                break
            self._expect(item_record, 'item', group.name)
            batch.append((item, item_record))
        # The recorded items, then batches of new ones while slots are free: an item that ends in this pass frees
        # its slot for the next batch, and a failure with 'fail' starts no more.
        started: list[tuple[dict[str, Any], CallRecord, Outcome]] = []
        failure: StepFailed | None = None
        active = 0
        while True:
            for item, item_record in batch:
                outcome = self._item(group, item, item_record, frame)
                started.append((item, item_record, outcome))
                if isinstance(outcome, Pending):
                    active += 1
                elif isinstance(outcome, Raised) and group.on_item_failure == 'fail' and failure is None:
                    failure = outcome.error
            new = [] if failure else items[len(started) : len(started) + max(0, group.max_concurrent - active)]
            if not new:
                break
            batch = []
            for item in new:
                item_record = CallRecord(
                    id=f'{address}[{item["key"]}]', kind='item', step=group.name, status='running', fields=item
                )
                self._open(item_record)
                batch.append((item, item_record))
        pending = Pending(groups=[record])
        for _, item_record, outcome in started:
            if isinstance(outcome, Pending):
                pending.add(outcome)
                pending.groups.append(item_record)
        rows = [self._row(item, item_record, outcome) for item, item_record, outcome in started]
        rows += [_index_row(item['key'], 'not_started') for item in items[len(started) :]]
        for row, (_, item_record, _) in zip(rows, started):
            if row['status'] != 'running':
                self._update(item_record, row['status'], reply=row['reply'], reason=row['reason'], files=row['files'])
        if failure is not None:
            outcome = self._fail(record, failure, pending, index=rows)
            if isinstance(outcome, Raised):
                frame.files[index_name] = self.files.index_path(record)
            return outcome
        if len(started) < len(items) or active:
            return pending
        self._update(record, 'done', index=rows)
        index_path = self.files.index_path(record)
        frame.files[index_name] = index_path
        results = [
            _result(
                ItemResult,
                copy.deepcopy({k: v for k, v in row.items() if k != 'files'}),
                f'{address}[{row["key"]}]',
                row['files'],
            )
            for row in rows
        ]
        return Returned(_result(ForeachResult, {'items': results}, address, {index_name: index_path}))

    def _item(self, group: Foreach, item: dict[str, Any], record: CallRecord, frame: Frame) -> Outcome:
        item_frame = Frame(record.id, frame, item)
        if isinstance(group.body, Call):
            outcome = self._yielded(group.body, item_frame)
            if isinstance(outcome, Returned):
                outcome = Returned(dict(vars(outcome.value)))
        else:
            outcome = self._drive(group.body, (self.ctx, SimpleNamespace(**copy.deepcopy(item))), item_frame)
        if isinstance(outcome, Returned) and not _is_json(outcome.value):
            raise FlowError(
                f'`{record.id}`: the body returned {outcome.value!r}, and an item returns a JSON value, its reply'
            )
        return outcome

    def _row(self, item: dict[str, Any], record: CallRecord, outcome: Outcome) -> dict[str, Any]:
        """The item's entry in the index: key, status, reply, reason, and the files of its latest done launches."""
        files: dict[str, str] = {}
        for inner in self.under.get(record.id, []):
            if inner.kind in LAUNCH_KINDS and inner.status == 'done':
                files.update(inner.files)
        if isinstance(outcome, Returned):
            return _index_row(item['key'], 'done', reply=outcome.value, files=files)
        if isinstance(outcome, Raised):
            return _index_row(item['key'], 'failed', reason=outcome.error.reason, files=files)
        return _index_row(item['key'], 'running', files=files)

    def _fail(self, record: CallRecord, failure: StepFailed, pending: Pending, **close: Any) -> Outcome:
        """A group whose branch or item failed: it waits for what is running, then closes failed and throws.

        close: the record's `branches`, or the `index` rows of a foreach, where a running item is cut.
        """
        for human in pending.humans:
            self._update(human, 'cancelled')
        for ask in pending.asks:
            self._cancel_ask(ask)
        if pending.running:
            return Pending(running=pending.running, groups=pending.groups)
        if 'index' in close:
            close['index'] = [
                {**row, 'status': 'cancelled'} if row['status'] == 'running' else row for row in close['index']
            ]
            for row in close['index']:
                item = self.latest.get(f'{record.id}[{row["key"]}]')
                if item is not None and row['status'] == 'cancelled':
                    self._update(item, 'cancelled', files=row['files'])
        for group in pending.groups:
            if group is not record:
                self._update(group, 'cancelled', **self.cut.get(id(group), {}))
        self._update(record, 'failed', **close)
        return Raised(failure)


def _branch_status(outcome: Outcome) -> str:
    """How a branch of a failed or cancelled parallel ended: done, failed, or cancelled while it had more to do."""
    if isinstance(outcome, Returned):
        return 'done'
    return 'failed' if isinstance(outcome, Raised) else 'cancelled'


def _index_row(
    key: str, status: str, reply: Any = None, reason: str | None = None, files: dict[str, str] | None = None
) -> dict[str, Any]:
    return dict(key=key, status=status, reply=reply, reason=reason, files=files or {})


def _flow_error(where: str, e: Exception) -> FlowError:
    frames = traceback.extract_tb(e.__traceback__)
    line = f' (line {frames[-1].lineno} of {os.path.basename(frames[-1].filename)})' if frames else ''
    return FlowError(f'the flow raised {type(e).__name__}: {e} at `{where}`{line}')


def _is_json(value: Any) -> bool:
    if value is None or isinstance(value, (bool, int, float, str)):
        return True
    if isinstance(value, (list, tuple)):
        return all(_is_json(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json(v) for k, v in value.items())
    return False


def _holds_result(value: Any) -> bool:
    if isinstance(value, RESULTS):
        return True
    if isinstance(value, dict):
        return any(_holds_result(v) for v in value.values())
    return isinstance(value, (list, tuple)) and any(_holds_result(v) for v in value)


def _pass(address: str, key: str, value: Any, inputs: dict[str, Any], reads: dict[str, str | None]) -> None:
    """A keyword argument of a call as lines of its message: a JSON value as `key: value`; a result, or a dict or
    list holding results, as `key.<path>: <field>` and `read key.<path>/<name>: <file>`."""
    if isinstance(value, (StepResult, ItemResult)):
        inputs.update({f'{key}.{name}': v for name, v in vars(value).items()})
    if isinstance(value, (StepResult, ForeachResult, ItemResult)):
        origin = _ORIGINS.get(id(value))
        if origin is None:
            raise FlowError(f'`{address}`: input {key!r} is {value!r}, not a result a yield returned')
        reads.update({f'{key}/{name}': path for name, path in origin.files.items()})
    elif isinstance(value, ParallelResult):
        for branch, v in vars(value).items():
            _pass(address, f'{key}.{branch}', v, inputs, reads)
    elif _holds_result(value):
        for part, v in value.items() if isinstance(value, dict) else enumerate(value):
            _pass(address, f'{key}.{part}', v, inputs, reads)
    elif _is_json(value):
        inputs[key] = value
    else:
        raise FlowError(f'`{address}`: input {key!r} is {value!r}; a call takes JSON values and results')


def _read_items(
    path: str | None, group: Foreach, proposed: dict[str, list[dict[str, Any]]]
) -> tuple[list[dict[str, Any]], str | None]:
    """The items of a foreach's `over` file, or why there are none to run.

    proposed: index rows by path that the replay has not written yet; such a file is read from here.
    """
    if path is None:
        return [], f'{group.over} is absent, no earlier step wrote it'
    if path in proposed:
        # Through JSON, so that the items are what the file will hold.
        items: Any = json.loads(json.dumps(proposed[path]))
    else:
        try:
            with open(path, encoding='utf-8') as f:
                items = json.load(f)
        except OSError as e:
            return [], f'{path}: {e.strerror}'
        except ValueError as e:
            return [], f'{path} is not JSON: {e}'
    if not isinstance(items, list):
        return [], f'{path} is not a JSON array of objects'
    if len(items) > group.max_items:
        return [], (
            f'{path} has {len(items)} items, more than max_items={group.max_items}. '
            f'Raise max_items in flow.py if the run can take that many, '
            f'or move this stage to a workflow native to the harness'
        )
    seen: set[str] = set()
    for i, item in enumerate(items):
        key = item.get('key') if isinstance(item, dict) else None
        if not isinstance(item, dict):
            return [], f'item {i} of {path} is not a JSON object'
        if not isinstance(key, str) or not NAME.fullmatch(key):
            return [], f'item {i} of {path} has key {json.dumps(key)}, not a string of letters, digits, _ . -'
        if key in seen:
            return [], f'item {i} of {path} repeats key {key!r}'
        seen.add(key)
    return items, None


# ---------- what the orchestrator and the executors read ----------

TEXT = {
    # printed for the orchestrator
    'launch': 'launch step `{label}` as a new subagent',
    'launch_continue': 'send step `{label}` as a follow-up message into the session of `{session}`{session_id}, not as a '
    'new launch',
    'launch_fork': 'launch step `{label}` as a fork of the session of `{session}`{session_id}, a new session that starts '
    'with a copy of that conversation',
    'launch_executor': ', executor `{executor}`: {spec}',
    'session_id': ', id `{session_id}`',
    'cannot_continue': 'if that session is gone, or your tool cannot send a message to a subagent that has finished, '
    'launch the step as a new subagent with the same message. Record its reply with: {command}',
    'cannot_fork': 'if that session is gone, or your tool cannot fork a session, launch the step as a new subagent '
    'with the same message. Record its reply with: {command}',
    'launch_together': '{count} steps to launch together, in one turn:',
    'launch_side_effects': '. Side effects: {side_effects}',
    'when_finishes': 'when it finishes: {command}',
    'ask': 'ask the human (`{label}`): {question}',
    'ask_choices': '  choices: {choices}. Map the answer to one of them; ask again if none fits.',
    'ask_free': '  free text: pass their words as they are.',
    'ask_fields': '  fields: {fields}. Take them from their words; leave out a field they did not give.',
    'ask_then': '  then: {command}',
    'waiting_for_human': 'waiting for the human on `{label}`. {choices}. When they answer: {command}.',
    'fields': '. Fields: {fields}',
    'choices': 'Choices: {choices}',
    'free_text': 'Free text',
    'side_effect_failure': 'ask the human: step `{label}` has side effects and ended {status}{reason}. '
    'On yes: {relaunch}. On no: {log} and stop.',
    'correct': 'the reply of step `{label}` did not pass the check ({problem}). Send this to the subagent that ran it, '
    'as a follow-up message in its session, not as a new launch:',
    'correct_then': 'when it answers: {command}',
    'correct_cannot': 'if your tool cannot send a message to a subagent that has finished: {command}',
    'still_running': 'still running: {labels}',
    'code_elsewhere': 'running in another flow.py command, code steps: {labels}',
    'withdraw': 'withdraw the question `{label}`: its group failed; tell the human no answer is needed',
    'withdraw_ask': 'withdraw the question whether to relaunch step `{label}`: its group failed, and it is not '
    'relaunched; tell the human no answer is needed',
    'idle': 'nothing is pending and the run has not ended. Report that to the human with the run directory, and stop.',
    'wait_for_end': 'wait: {labels}. The run ends {status} once they are recorded.',
    'ended': 'end: {status} ({why}). The run is over. Report to the human: status {status}, run directory {run}{report}.',
    'final_table': 'Then show the human this table as it is, as markdown and not in a code block:',
    'reason': ' ({reason})',
    'report': ', {report}',
    # placeholders inside the commands the orchestrator fills in
    'reply_arg': "'<the last JSON object of its message>'",
    'session_arg': "--session '<the id your tool gave this subagent, or leave the flag out if it gave none>'",
    'uncorrectable_reply': '\'{"status": "failed", "reason": "invalid reply, and its executor could not be asked again"}\'',
    'answer_arg': "'<the choice>' '<their words verbatim, or - to read them from stdin>'",
    'answer_free_arg': "'<their words verbatim, or - to read them from stdin>'",
    'answer_json_arg': "'{{{keys}}}' '<their words verbatim, or - to read them from stdin>'",
    'answer_json_choice': '"choice": "<the choice>"',
    'answer_json_field': '"{name}": <value, if given>',
    'log_arg': "'<their decision>'",
    # sent to the executor, between the message markers
    'message_open': '--- message ---',
    'message_read': 'Read {common}, then {prompt}, and do what they say.',
    'message_repo': 'repo: {repo}',
    'message_run': 'run: {run}',
    'message_input': '{key}: {value}',
    'message_write': 'write {name}: {path}',
    'message_file': 'read {name}: {path}',
    'message_schema': 'reply schema: {path}',
    'absent': 'absent, no earlier step wrote it',
    'message_partial': 'The tree may hold a partial earlier attempt.',
    'message_correct': 'Your final message did not pass the check: {problem}. Do not redo the step and change nothing. '
    'Reply with one JSON object that fits {schema} for the work already done, and nothing else. '
    'If the work is not done, reply failed with a one-line reason.',
    'message_close': '--- end of message ---',
    'missing_repo': '<repo: not among the inputs>',
    'missing_input': '<not among the inputs>',
    'missing_executor': '<executor not declared>',
    'executor': 'executor `{name}`: {description}',
    'executors_start': (
        'To give this run another description for one of them, add "executors": {"<name>": "<description>"} '
        'to the inputs of `start`.'
    ),
    'executors_whole': (
        'A description is one line and replaces the listed one whole, so keep what the human did not ask to change.'
    ),
    'executors_every_launch': (
        'It holds for every launch of its executor to the end of the run. When the request covers only some of '
        'those launches, such as the first review alone, tell the human so and ask whether to pass it.'
    ),
    'executors_rest': (
        "A part of the request no executor covers is the human's instruction for the steps `flow.py` lists with no "
        'executor.'
    ),
    'no_executors': (
        "flow.py declares no executors, so `start` takes none. The request is the human's instruction for the steps "
        '`flow.py` lists with no executor.'
    ),
}


class Renderer:
    """Turns a plan into the lines the orchestrator reads on stdout. The wording lives in TEXT."""

    def __init__(self, rb: Runbook, run_dir: str, state: RunState) -> None:
        self.rb = rb
        self.run_dir = run_dir
        self.state = state
        self.files = RunFiles(run_dir)
        self.labels = _by_label(state.calls)

    def _command(self, *args: str, placeholder: str = '') -> str:
        command = ' '.join((self.rb.cmd, shlex.quote(self.run_dir), *(shlex.quote(arg) for arg in args)))
        return f'{command} {placeholder}' if placeholder else command

    @staticmethod
    def _labels(records: list[CallRecord]) -> str:
        return ', '.join(f'`{r.label}`' for r in records)

    def wait_for_end(self, ending: Ending, running: list[CallRecord]) -> list[str]:
        return [TEXT['wait_for_end'].format(labels=self._labels(running), status=ending.end.status)]

    def correction(self, record: CallRecord, problem: str) -> list[str]:
        """What the orchestrator sends the executor whose reply did not pass the check."""
        body = TEXT['message_correct'].format(problem=problem, schema=self.files.schema_path(record))
        return [
            TEXT['correct'].format(label=record.label, problem=problem),
            TEXT['message_open'],
            body,
            TEXT['message_close'],
            TEXT['correct_then'].format(command=self._command('reply', record.label, placeholder=TEXT['reply_arg'])),
            TEXT['correct_cannot'].format(
                command=self._command('reply', record.label, placeholder=TEXT['uncorrectable_reply'])
            ),
        ]

    def withdrawn(self, records: list[CallRecord]) -> list[str]:
        """Questions the orchestrator asked that a failing group closed: a human step's, or a side-effect step's."""
        return [
            TEXT['withdraw' if record.kind == 'human' else 'withdraw_ask'].format(label=record.label)
            for record in records
        ]

    def ended(self, ending: Ending, report: str) -> list[str]:
        return [
            TEXT['ended'].format(
                status=ending.end.status,
                why=ending.why,
                run=self.run_dir,
                report=TEXT['report'].format(report=report) if report else '',
            )
        ]

    def pending(self, plan: Plan, opened: list[Proposal]) -> list[str]:
        """The lines for what is open: questions, launches, waits. Blocks are separated by an empty line."""
        new = {id(p.record) for p in opened}
        blocks: list[list[str]] = [
            [self._side_effect_failure(record) for record in plan.asks]
            + [self._waiting_for_human(record) for record in plan.humans if id(record) not in new]
        ]
        launches = [p for p in opened if p.record.kind == 'step']
        if len(launches) > 1:
            blocks.append([TEXT['launch_together'].format(count=len(launches))])
        for proposal in opened:
            blocks.append(self._ask(proposal) if proposal.record.kind == 'human' else self._launch(proposal))
        tail: list[str] = []
        running = [record for record in plan.running if id(record) not in new and record.kind != 'code']
        if running:
            tail.append(TEXT['still_running'].format(labels=self._labels(running)))
        code = [record for record in plan.running if record.kind == 'code']
        if code:
            tail.append(TEXT['code_elsewhere'].format(labels=self._labels(code)))
        if plan.idle and not opened:
            tail.append(TEXT['idle'])
        blocks.append(tail)
        lines: list[str] = []
        for block in filter(None, blocks):
            lines += ([''] if lines else []) + block
        return lines

    def _side_effect_failure(self, record: CallRecord) -> str:
        reason = (record.reply or {}).get('reason')
        return TEXT['side_effect_failure'].format(
            label=record.label,
            status=record.status,
            reason=TEXT['reason'].format(reason=reason) if reason else '',
            relaunch=self._command('relaunch', record.label),
            log=self._command('log', placeholder=TEXT['log_arg']),
        )

    def _human(self, record: CallRecord) -> HumanStep:
        step = self.rb.steps.get(record.step)
        if not isinstance(step, HumanStep):
            raise CommandError(f'`{record.label}` asks human step `{record.step}`, which flow.py does not declare')
        return step

    def _waiting_for_human(self, record: CallRecord) -> str:
        step = self._human(record)
        choices = TEXT['choices'].format(choices=' | '.join(step.choices)) if step.choices else TEXT['free_text']
        if step.reply:
            choices += TEXT['fields'].format(fields=self._fields(step))
        return TEXT['waiting_for_human'].format(
            label=record.label, choices=choices, command=self._answer_command(step, record)
        )

    def _answer_command(self, step: HumanStep, record: CallRecord) -> str:
        arg = TEXT['answer_arg'] if step.choices else TEXT['answer_free_arg']
        if step.reply:
            keys = ([TEXT['answer_json_choice']] if step.choices else []) + [
                TEXT['answer_json_field'].format(name=name) for name in step.reply
            ]
            arg = TEXT['answer_json_arg'].format(keys=', '.join(keys))
        return self._command('answer', record.label, placeholder=arg)

    @staticmethod
    def _fields(step: HumanStep) -> str:
        """The reply fields of a human step as the orchestrator reads them: name, type, description."""
        parts = []
        for name, declared in step.reply.items():
            schema = _field_schema(declared)
            kind = f' ({schema["type"]})' if isinstance(schema.get('type'), str) else ''
            about = f': {schema["description"]}' if schema.get('description') else ''
            parts.append(f'{name}{kind}{about}')
        return '; '.join(parts)

    def _ask(self, proposal: Proposal) -> list[str]:
        record = proposal.record
        step = self._human(record)
        lines = [TEXT['ask'].format(label=record.label, question=proposal.question)]
        if step.choices:
            lines.append(TEXT['ask_choices'].format(choices=' | '.join(step.choices)))
        else:
            lines.append(TEXT['ask_free'])
        if step.reply:
            lines.append(TEXT['ask_fields'].format(fields=self._fields(step)))
        lines.append(TEXT['ask_then'].format(command=self._answer_command(step, record)))
        return lines

    def _launch(self, proposal: Proposal) -> list[str]:
        record = proposal.record
        step = self.rb.steps[record.step]
        assert isinstance(step, Step)
        way = 'continue' if record.session else 'fork' if record.fork_session and not record.new_session else ''
        session = _session_root(record, self.labels) if way else None
        session_id = self.labels[session].session_id if session else None
        headline = TEXT[f'launch_{way}' if way else 'launch'].format(
            label=record.label,
            session=session,
            session_id=TEXT['session_id'].format(session_id=session_id) if session_id else '',
        )
        if record.executor is not None:
            executor = self.rb.executors.get(record.executor)
            declared = executor.description if executor else TEXT['missing_executor']
            headline += TEXT['launch_executor'].format(
                executor=record.executor, spec=self.state.executors.get(record.executor, declared)
            )
        if step.side_effects:
            headline += TEXT['launch_side_effects'].format(side_effects=step.side_effects)
        lines = [headline, TEXT['message_open'], *self._message(step, proposal), TEXT['message_close']]
        # The id is asked for where a later call may need it: from a call that runs in a session or opens one the
        # flow asked for. A launch no call has continued yet is not asked, so other runbooks print what they did.
        reply_args = TEXT['reply_arg']
        if record.continue_session or record.fork_session:
            reply_args = f'{TEXT["session_arg"]} {reply_args}'
        lines.append(TEXT['when_finishes'].format(command=self._command('reply', record.label, placeholder=reply_args)))
        if way:
            command = self._command('reply', record.label, '--new-session', placeholder=reply_args)
            lines.append(TEXT[f'cannot_{way}'].format(command=command))
        return lines

    def _message(self, step: Step, proposal: Proposal) -> list[str]:
        record, inputs = proposal.record, self.state.inputs
        lines = [
            TEXT['message_read'].format(
                common=os.path.join(self.rb.here, 'prompts', 'common.md'),
                prompt=os.path.join(self.rb.here, step.prompt),
            ),
            TEXT['message_repo'].format(repo=inputs.get('repo', TEXT['missing_repo'])),
            TEXT['message_run'].format(run=self.run_dir),
        ]
        for item in step.inputs:
            if isinstance(item, tuple):
                key, value = item
            else:
                key, value = item, inputs.get(item, TEXT['missing_input'])
            lines.append(TEXT['message_input'].format(key=key, value=_line_value(value)))
        for key, value in (*record.inputs.items(), *proposal.item.items()):
            lines.append(TEXT['message_input'].format(key=key, value=_line_value(value)))
        for name, path in record.writes.items():
            lines.append(TEXT['message_write'].format(name=name, path=path))
        for name, path in record.files_in.items():
            lines.append(TEXT['message_file'].format(name=name, path=path or TEXT['absent']))
        lines.append(TEXT['message_schema'].format(path=self.files.schema_path(record)))
        if record.attempt > 1:
            lines.append(TEXT['message_partial'])
        return lines


def _line_value(value: Any) -> str:
    """A value as one line of a launch message: a string with no line break as it is, anything else as JSON."""
    if isinstance(value, str) and '\n' not in value and '\r' not in value:
        return value
    return json.dumps(value, ensure_ascii=False)


# ---------- the status of a run ----------
# What `status` prints and the table `end` prints, over the records as state.json holds them.

MARKS = {
    'done': '✓',
    'running': '●',
    'waiting': '?',
    'failed': '✗',
    'interrupted': '✗',
    'cancelled': '✗',
    'blocked': '!',
    'not_started': '·',
}
GROUP_KINDS = ('parallel', 'foreach')
WAITING = 'waiting for the human'
# A group's header counts its branches or items by status, in this order; failed lists their keys.
COUNTS = (
    ('done', ('done',)),
    ('failed', ('failed', 'blocked', 'interrupted')),
    ('cancelled', ('cancelled',)),
    ('running', ('running',)),
    ('waiting', ('waiting',)),
    ('not started', ('not_started',)),
)
# A foreach of more items than this shows in the final table only the items that started and did not end done.
TABLE_ITEMS = 20
TABLE_INDENT = '&nbsp;' * 3
TABLE_HEAD = ['| | step | executor | time | result | files |', '|---|---|---|---|---|---|']


def status_text(run_dir: str, state: RunState, now: datetime, tail: int = 0) -> str:
    """The text status: a header line, then the lines of _layout(), indented two spaces per depth.

    The calls of main are aligned among themselves, and the rows of each group among themselves. With tail, only the
    last tail rows show, after a line with the count of those cut and the headers of the groups the first one sits in,
    each named by its address.
    """
    entries = _layout([record.to_json() for record in state.calls])
    texts = ['  ' * e['depth'] + e['header'] if e['type'] in GROUP_KINDS else '' for e in entries]
    by_group: dict[str | None, list[int]] = {}
    for i, e in enumerate(entries):
        if e['type'] not in GROUP_KINDS:
            by_group.setdefault(e['group'], []).append(i)
    for indexes in by_group.values():
        rows = []
        for i in indexes:
            e = entries[i]
            middle = [e['label'], e['step']] if e['group'] else [e['label']]
            rows.append([e['mark'], *middle, e['executor'] or '', _row_duration(e, now), e['note']])
        for i, line in zip(indexes, _aligned(rows)):
            texts[i] = '  ' * entries[i]['depth'] + line
    out = [f'{os.path.basename(run_dir)} · {state.runbook} · {state.status}']
    rows_at = [i for i, e in enumerate(entries) if e['type'] not in GROUP_KINDS]
    if 0 < tail < len(rows_at):
        cut = rows_at[-tail]
        above = len(rows_at) - tail
        out.append(f'… {above} {"row" if above == 1 else "rows"} above')
        # The row a nested group sits under may be cut, so each header names its group by address.
        context = [e for e in entries[:cut] if e['type'] in GROUP_KINDS and e['id'] in entries[cut]['within']]
        texts = [
            '  ' * e['depth'] + f'{e["type"]} {e["id"].removeprefix("main/")}: {e["counts"]}' for e in context
        ] + texts[cut:]
    return '\n'.join(out + texts)


def _now() -> datetime:
    """The clock the status times open calls against: utc_now(), parsed."""
    now = _parse_time(utc_now())
    assert now is not None
    return now


def final_table(run_dir: str, state: RunState, now: datetime) -> list[str]:
    """The run's state as a markdown table: a row per line of _layout(), nesting as `&nbsp;` in the step cell, and
    links to the files of each row that are in the run directory. A foreach of more than TABLE_ITEMS items keeps only
    the items that started and did not end done, with what is nested in them: its header counts the rest."""
    names = set(os.listdir(run_dir))
    entries = _layout([record.to_json() for record in state.calls])
    items: dict[str, list[dict[str, Any]]] = {}
    for e in entries:
        if e['type'] == 'item':
            items.setdefault(e['group'], []).append(e)
    quiet = ('done', 'not_started')
    hidden = {i['id'] for group in items.values() if len(group) > TABLE_ITEMS for i in group if i['status'] in quiet}
    lines = list(TABLE_HEAD)
    for e in entries:
        address = e['id']
        if any(address[:i] in hidden for i, c in enumerate(address + '/') if c == '/'):
            continue
        if e['type'] in GROUP_KINDS:
            level = 2 * (e['depth'] - 1)
            step = f'**{e["type"]} {e["name"]}**'
            cells = [e['mark'], step, '', '', e['counts'], _links(run_dir, [e['index']], names)]
        else:
            level = 0 if e['group'] is None else 2 * (e['depth'] - 1) + 1
            step = f'{e["label"]} · {e["step"]}' if e['group'] and e['step'] else e['label']
            time = _row_duration(e, now)
            cells = [e['mark'], step, e['executor'] or '', time, e['note'], _links(run_dir, e['paths'], names)]
        cells[1] = TABLE_INDENT * level + cells[1]
        lines.append('|' + '|'.join(f' {_cell(c)} ' if c else ' ' for c in cells) + '|')
    return lines


def _cell(text: str) -> str:
    """Text as one table cell: line breaks as spaces, `|` escaped."""
    return re.sub(r'\r\n|[\r\n]', ' ', text).replace('|', '\\|')


def _links(run_dir: str, paths: list[Any], names: set[str]) -> str:
    """Links to the files of these paths that are in the run directory, matched by name. A target is URL-encoded,
    with `/` as the separator."""
    links = []
    for name in dict.fromkeys(os.path.basename(p) for p in paths if isinstance(p, str)):
        if name in names:
            target = os.path.join(run_dir, name).replace(os.sep, '/')
            links.append(f'[{name}]({urllib.parse.quote(target, safe="/:")})')
    return ', '.join(links)


def _row_duration(entry: dict[str, Any], now: datetime) -> str:
    """The duration of a row of _layout(): to now while it is open."""
    status = 'running' if entry['open'] else 'done'
    return _duration({'status': status, 'started_at': entry['started_at'], 'ended_at': entry['ended_at']}, now)


def _label(call: dict[str, Any]) -> str:
    """The attempt's address as commands name it, without the leading main/: fix, then fix@2."""
    attempt = call.get('attempt', 1)
    full = str(call.get('id', '')) + (f'@{attempt}' if attempt != 1 else '')
    return full.removeprefix('main/')


def _mark(status: Any) -> str:
    return MARKS.get(str(status), ' ')


def _executor_name(call: dict[str, Any]) -> Any:
    """The executor the attempt ran on, `code` for a code step."""
    return 'code' if call.get('kind') == 'code' else call.get('executor')


def _paths(call: dict[str, Any]) -> list[Any]:
    """The files the attempt was told to write, what it wrote, and a code step's log."""
    return [*(call.get('writes') or {}).values(), *(call.get('files') or {}).values(), call.get('log')]


def _owner(address: str, groups: dict[str, str]) -> tuple[str, str] | None:
    """The innermost of groups, address to kind, that the address sits in, with the key of its branch or item there;
    None for an address of main outside any group."""
    for end in range(len(address) - 1, 0, -1):
        cut, group = address[end], address[:end]
        if (cut, groups.get(group)) in (('/', 'parallel'), ('[', 'foreach')):
            rest = address[end + 1 :]
            return group, rest.split('/', 1)[0] if cut == '/' else rest.split(']', 1)[0]
    return None


def _layout(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The lines of the status and of the final table, in the order things were opened.

    Each is a dict with `type`, `id` (an address), `depth` and `within`, the groups around it, outermost first. A
    group's header, type 'parallel' or 'foreach', has `name` (relative to the row it sits in), `mark`, `counts`,
    `header` (the line of the text status) and `index`; its branches and items follow it, each followed by its own
    groups, one level deeper. A row, type 'call', 'branch' or 'item', has `group` (None for a call of main), `label`,
    `step`, `status`, `mark`, `executor`, `started_at`, `ended_at`, `open`, `note`, and `paths`, the files of the
    launch it shows. A call of main shows its latest attempt. A branch or an item shows the launch it waits on, else
    the one that ended last, or for a branch a group directly in it that ended later; its `step` names that launch or
    group relative to the row.
    """
    kinds: dict[str, str] = {}
    groups: dict[str, dict[str, Any]] = {}
    members: dict[str, dict[str, dict[str, Any]]] = {}
    top: list[tuple[str, str]] = []
    launches: dict[str, list[dict[str, Any]]] = {}

    def member(place: tuple[str, str]) -> dict[str, Any]:
        return members[place[0]].setdefault(place[1], {'record': None, 'launches': [], 'groups': [], 'calls': []})

    for record in calls:
        address, kind = record['id'], record['kind']
        place = _owner(address, kinds)
        if kind in GROUP_KINDS:
            kinds[address], groups[address], members[address] = kind, record, {}
            if place is None:
                top.append(('group', address))
            else:
                member(place)['groups'].append(address)
                if kinds[place[0]] == 'parallel':
                    member(place)['calls'].append(record)
        elif kind == 'item' and place is not None and kinds[place[0]] == 'foreach':
            member(place)['record'] = record
        elif kind in LAUNCH_KINDS and place is None:
            if address not in launches:
                launches[address] = []
                top.append(('call', address))
            launches[address].append(record)
        elif kind in LAUNCH_KINDS:
            while place is not None:
                member(place)['launches'].append(record)
                member(place)['calls'].append(record)
                place = _owner(place[0], kinds)

    lines: list[dict[str, Any]] = []

    def add_group(address: str, base: str, depth: int, within: list[str]) -> None:
        record, kind = groups[address], kinds[address]
        if kind == 'foreach':
            listed = [i['key'] for i in record.get('items') or [] if isinstance(i, dict) and 'key' in i]
            keys = [str(k) for k in dict.fromkeys([*listed, *members[address]])]
        else:
            keys = [str(k) for k in dict.fromkeys([*members[address], *(record.get('branches') or {})])]
        name = address[len(base) + 1 :] if address.startswith(base + '/') else address
        header: dict[str, Any] = {
            'type': kind,
            'id': address,
            'depth': depth,
            'within': within,
            'name': name,
            'mark': _mark(record['status']),
            'index': record.get('index'),
        }
        lines.append(header)
        statuses = []
        for key in keys:
            found = members[address].get(key) or {'record': None, 'launches': [], 'groups': [], 'calls': []}
            row = _member_row(record, kind, key, found)
            statuses.append((key, row['status']))
            lines.append({**row, 'group': address, 'depth': depth, 'within': [*within, address]})
            for inner in found['groups']:
                add_group(inner, row['id'], depth + 1, [*within, address])
        counts = _counts(statuses) or ('no items' if kind == 'foreach' else 'no branches')
        header['counts'] = record.get('problem') or counts
        header['header'] = f'{kind} {name}: {header["counts"]}'

    for kind, address in top:
        if kind == 'group':
            add_group(address, 'main', 1, [])
            continue
        attempts = launches[address]
        latest = attempts[-1]
        lines.append(
            {
                'type': 'call',
                'id': address,
                'depth': 0,
                'within': [],
                'group': None,
                'label': _label(latest),
                'step': '',
                'status': latest['status'],
                'mark': _mark(latest['status']),
                'executor': _executor_name(latest),
                'started_at': latest.get('started_at'),
                'ended_at': latest.get('ended_at'),
                'open': latest['status'] in OPEN,
                'note': _summary(latest),
                'paths': _paths(latest),
            }
        )
    return lines


def _member_row(group: dict[str, Any], kind: str, key: str, found: dict[str, Any]) -> dict[str, Any]:
    """The row of a branch of a parallel or an item of a foreach. found['calls'] holds its launches and, in a branch,
    the records of the groups right in it, in the order they opened.

    An item's status is its record's, `not_started` without one; a branch's is the parallel's record of it once the
    parallel has ended, else running or waiting while a launch in it is open, else that of the launch or nested group
    that ended last: the parallel records how its branches ended only when it closes.
    """
    address = f'{group["id"]}/{key}' if kind == 'parallel' else f'{group["id"]}[{key}]'
    launches: list[dict[str, Any]] = found['launches']
    item: dict[str, Any] | None = found['record']
    opened = [c for c in launches if c['status'] in OPEN]
    asking = [c for c in opened if c['status'] == 'waiting']
    # One fixed format: the latest end is the largest string. Calls in nested branches end out of launch order. An end
    # has second precision: a tie goes to the call opened later, but not over a group it sits in, which ends after it.
    last: dict[str, Any] | None = None
    for c in found['calls']:
        at = c.get('ended_at')
        if _parse_time(at) is None:
            continue
        inside = (
            last is not None
            and last['kind'] in GROUP_KINDS
            and c['id'].startswith((f'{last["id"]}/', f'{last["id"]}['))
        )
        if last is None or str(at) > str(last['ended_at']) or (at == last['ended_at'] and not inside):
            last = c
    shown = (asking or opened or ([last] if last else launches) or [None])[-1]
    live = 'waiting' if asking else 'running'
    branches = group.get('branches')
    if kind == 'foreach':
        status = 'not_started' if item is None else live if item['status'] in OPEN else str(item['status'])
    elif isinstance(branches, dict) and key in branches:
        status = str(branches[key])
    elif opened:
        status = live
    else:
        latest = str(shown['status']) if shown else ''
        status = 'failed' if latest == 'blocked' else latest
    if item is not None and status == 'done':
        note = _reply_text(item.get('reply'))
    elif item is not None and status == 'failed':
        note = str(item.get('reason') or '')
    elif status == 'cancelled':
        note = 'cancelled'
    elif shown is not None and shown['kind'] in GROUP_KINDS:
        note = str(shown.get('problem') or '')
    else:
        note = _summary(shown) if shown else ''
    if shown is None:
        step = 'not started' if status == 'not_started' else ''
    else:
        step = shown['id'][len(address) + 1 :] if shown['id'].startswith(address + '/') else str(shown['step'])
        attempt = shown.get('attempt', 1)
        step += f'@{attempt}' if attempt != 1 else ''
    if item is not None:
        started, ended = item.get('started_at'), item.get('ended_at')
    else:
        starts = [str(c['started_at']) for c in found['calls'] if _parse_time(c.get('started_at')) is not None]
        started = min(starts) if starts else None
        ended = last.get('ended_at') if last else None
    return {
        'type': 'branch' if kind == 'parallel' else 'item',
        'id': address,
        'label': key if kind == 'parallel' else f'[{key}]',
        'step': step,
        'status': status,
        'mark': _mark(status),
        'executor': _executor_name(shown or {}),
        'started_at': started,
        'ended_at': ended,
        'open': status in OPEN,
        'note': note,
        'paths': _paths(shown) if shown is not None and shown['kind'] in LAUNCH_KINDS else [],
    }


def _counts(members: list[tuple[str, str]]) -> str:
    """'1 done, 1 failed (billing), 2 running' for (key, status) pairs: the counts that are not zero."""
    parts = []
    for name, statuses in COUNTS:
        keys = [key for key, status in members if status in statuses]
        if keys:
            parts.append(f'{len(keys)} {name} ({", ".join(keys)})' if name == 'failed' else f'{len(keys)} {name}')
    return ', '.join(parts)


def _parse_time(value: Any) -> datetime | None:
    """A state.json timestamp, or None when it is absent or malformed."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, TIME_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _duration(call: dict[str, Any], now: datetime) -> str:
    """m:ss or h:mm:ss from started_at to ended_at, or to now for an open attempt; empty without timestamps."""
    start = _parse_time(call.get('started_at'))
    stop = now if call.get('status') in OPEN else _parse_time(call.get('ended_at'))
    if start is None or stop is None:
        return ''
    seconds = max(0, int((stop - start).total_seconds()))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def _reply_text(reply: Any) -> str:
    """A reply as the status shows it: an object's fields as k: v, ..., a string as it is, any other value as JSON."""
    if isinstance(reply, dict):
        return ', '.join(
            f'{k}: {_reply_text(v) if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}'
            for k, v in reply.items()
        )
    if reply is None:
        return ''
    return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)


def _summary(call: dict[str, Any]) -> str:
    """The reply fields of a done step, the human's choice and fields, the reason of a failed or blocked one."""
    status = call['status']
    reply = dict(call.get('reply') or {})
    if status == 'waiting':
        return WAITING
    if status in ('interrupted', 'cancelled'):
        return status
    if status in ('failed', 'blocked'):
        return str(reply.get('reason', ''))
    if status != 'done':
        return ''
    choice = [str(reply.pop('choice'))] if call['kind'] == 'human' and 'choice' in reply else []
    return ', '.join([*choice, _reply_text(reply)] if reply else choice)


def _aligned(rows: list[list[str]]) -> list[str]:
    """Rows of [mark, *columns, duration, note] as lines, each column as wide as its widest cell; empty ones go."""
    if not rows:
        return []
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    last = len(widths) - 2
    if widths[last]:
        widths[last] = max(widths[last], 5)
    lines = []
    for row in rows:
        cells = [
            row[i].rjust(widths[i]) if i == last else row[i].ljust(widths[i]) for i in range(1, last + 1) if widths[i]
        ]
        lines.append(f'{row[0]} {"  ".join(cells)}  {row[-1]}'.rstrip())
    return lines


# ---------- inputs ----------


def _coerce(value: Any, typ: type) -> Any:
    """Command-line inputs arrive as strings: '2' for an int, 'true' or 'false' for a bool."""
    if isinstance(value, str):
        if typ is int and re.fullmatch(r'-?[0-9]+', value):
            return int(value)
        if typ is bool and value in ('true', 'false'):
            return value == 'true'
    return value


def _is_of_type(value: Any, typ: type) -> bool:
    return isinstance(value, typ) and not (typ is int and isinstance(value, bool))


def _resolve_inputs(spec: dict[str, Any], given: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The run's inputs, and what is wrong with the given ones."""
    inputs: dict[str, Any] = {}
    problems: list[str] = []
    for name, declared in spec.items():
        required = isinstance(declared, type)
        typ = declared if required else type(declared)
        if name in given:
            value = _coerce(given[name], typ)
            if not _is_of_type(value, typ):
                problems.append(f'input {name!r} must be {typ.__name__}, got {json.dumps(value)}')
            inputs[name] = value
        elif required:
            problems.append(f'input {name!r} is required')
        else:
            inputs[name] = copy.deepcopy(declared)
    problems += [f'input {name!r} is not declared' for name in given if name not in spec]
    return inputs, problems


def _resolve_executors(declared: dict[str, Executor], given: Any) -> tuple[dict[str, str], list[str]]:
    """The descriptions `start` was given for this run by executor name, and what is wrong with them."""
    if not isinstance(given, dict):
        return {}, [f'{EXECUTORS_KEY} must be a JSON object of executor names, each with its description']
    executors: dict[str, str] = {}
    problems: list[str] = []
    for name, description in given.items():
        if name not in declared:
            problems.append(f'executor {name!r} is not declared')
        elif not isinstance(description, str):
            problems.append(f'executor {name!r}: description takes a string, got {json.dumps(description)}')
        # splitlines, as runbook-viewer reads progress.md: a form feed or U+2028 ends a line there too.
        elif not description.strip() or description.splitlines() != [description]:
            problems.append(f'executor {name!r}: description takes one line that is not blank')
        else:
            executors[name] = description
    if any(name not in declared for name in given):
        names = ', '.join(f'`{name}`' for name in declared)
        problems.append(f'flow.py declares {names}' if names else 'flow.py declares no executors')
    return executors, problems


# ---------- runbook ----------


@dataclass(frozen=True)
class Command:
    """A CLI command on a run directory: its handler and how many arguments it takes."""

    handler: Callable[[Runbook, str, list[str]], RunState]
    usage: str
    min_args: int
    max_args: int | None


class Runbook:
    """The declarations of a runbook's flow.py and the engine that runs them."""

    def __init__(self) -> None:
        self.steps: dict[str, AnyStep] = {}
        self.flow_fn: Callable[[Context], Generator[Any, Any, Any]] | None = None
        self.input_spec: dict[str, Any] = {}
        self.executors: dict[str, Executor] = {}
        self.here = os.path.dirname(os.path.abspath(sys.argv[0]))
        # Set by `reply` when it asks the executor to correct its reply; printed before what the run does next.
        self._correcting: tuple[CallRecord, str] | None = None
        # Labels of the calls this command closed: if a group drops the question one raises, none was asked yet.
        # Holds for this command only: if its flow raises, the next command withdraws the question though none was asked.
        self._closed: set[str] = set()
        self._lock: RunLock | None = None
        flow = os.path.join(self.here, os.path.basename(sys.argv[0]))
        # Under `uv run`, sys.executable is an environment in uv's cache, gone after `uv cache clean`.
        launcher = 'uv run' if 'UV' in os.environ else shlex.quote(sys.executable)
        self.cmd = f'{launcher} {shlex.quote(flow)}'

    def inputs(self, **spec: Any) -> None:
        """Inputs of a run. A type (str, int, bool) is required; a value is a default of its type."""
        if EXECUTORS_KEY in spec:
            raise ValueError(
                f'inputs: {EXECUTORS_KEY!r} is not a name for an input: start takes executor descriptions under it'
            )
        self.input_spec = spec

    def executor(self, name: str, description: str) -> Executor:
        """An executor for steps to take. description: the work it does and the settings its steps need, such as
        model, tool, effort, cwd; printed with every launch. The name is what state.json and the launches record."""
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError(f'executor {name!r}: the name must be letters, digits, _ . -')
        if name in self.executors:
            raise ValueError(f'executor {name!r} is already declared')
        if not isinstance(description, str):
            raise TypeError(f'executor {name!r}: description takes a string, got {description!r}')
        executor = Executor(name, description)
        self.executors[name] = executor
        return executor

    def find_executor(self, executor: Executor | str) -> Executor | None:
        """This Runbook's executor, given as itself or by its name; None for a foreign one or an undeclared name."""
        if isinstance(executor, str):
            return self.executors.get(executor)
        if isinstance(executor, Executor) and self.executors.get(executor.name) is executor:
            return executor
        return None

    def step(
        self,
        name: str,
        *,
        prompt: str,
        executor: Executor | None = None,
        inputs: Iterable[str | tuple[str, Any]] = (),
        reply: dict[str, Any] | None = None,
        reads: Iterable[str] = (),
        writes: Iterable[str] = (),
        side_effects: str | None = None,
    ) -> Step:
        """A step an executor runs. The flow launches it with `r = yield step(...)`.

        executor: what executor() returned; a call can pick another one, `step(executor=light)`. Without one the
        orchestrator launches the step as any subagent of its own, on the model its settings pick.
        inputs: names taken from the run's inputs, or (key, value) pairs passed as they are.
        reply: {field: type or JSON Schema of the field} the executor's JSON carries beyond status. The engine
        writes the reply's schema for the executor from it, and checks each field's presence and type.
        writes: names of the files the step writes. Each launch writes <run>/<NN>-<name>, NN being its record's
        place in the run, and the launch message gives the path.
        reads: names of the files the step reads: another step's output, given as the latest such file in the
        calling generator's scope or as absent; an input file under <run>, given as it is; or 'working tree',
        which is not passed.
        side_effects: what the step does outside the tree; such a step is never relaunched without the human.
        """
        self._check_declaration(name, inputs=inputs, reads=reads, writes=writes)
        if executor is not None and (not isinstance(executor, Executor) or self.find_executor(executor) is None):
            raise TypeError(f'step {name!r}: executor is {executor!r}, not what executor() of this flow.py returned')
        reads, writes = list(reads), list(writes)
        _check_strings(name, 'prompt', [prompt])
        _check_strings(name, 'reads', reads)
        _check_strings(name, 'writes', writes)
        if side_effects is not None:
            _check_strings(name, 'side_effects', [side_effects], empty_ok=True)
        inputs = list(inputs)
        for item in inputs:
            if not isinstance(item, str) and not (
                isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str)
            ):
                raise TypeError(f'step {name!r}: inputs item {item!r} is neither a name nor a (key, value) pair')
        _check_reply_names(name, reply, RESERVED)
        step = Step(
            name=name,
            executor=executor,
            prompt=prompt,
            inputs=inputs,
            reply=reply or {},
            reads=list(reads),
            writes=list(writes),
            side_effects=side_effects,
        )
        _check_reply_declaration(step)
        self.steps[name] = step
        return step

    def human(
        self,
        name: str,
        *,
        question: str,
        choices: Iterable[str] = (),
        reply: dict[str, Any] | None = None,
        writes: str | None = None,
    ) -> HumanStep:
        """A question to the human. The flow asks it with `a = yield human_step()`.

        choices: the strings a.choice is one of; the orchestrator maps the answer to one of them. Without
        choices the step takes free text and a.choice is the text whole.
        reply: {field: type or JSON Schema of the field} the orchestrator takes from the human's words next to
        the choice, as a.<field>. A field the human did not give is its schema's `default`, or None.
        writes: a file name the engine writes the human's verbatim words to, numbered like a step's output.
        question: what the orchestrator asks; <run>/<name> in it becomes that file in the calling generator's scope.
        """
        self._check_declaration(name, choices=choices)
        choices = list(choices)
        _check_strings(name, 'question', [question], empty_ok=True)
        _check_strings(name, 'choices', choices)
        if writes is not None:
            _check_strings(name, 'writes', [writes])
        _check_reply_names(name, reply, RESERVED_HUMAN)
        step = HumanStep(name=name, question=question, choices=choices, reply=reply or {}, writes=writes)
        _check_reply_declaration(step)
        self.steps[name] = step
        return step

    def code(
        self,
        name: str,
        *,
        run: Callable[..., dict[str, Any]],
        reply: dict[str, Any] | None = None,
        reads: Iterable[str] = (),
        writes: Iterable[str] = (),
        side_effects: str | None = None,
    ) -> CodeStep:
        """A step flow.py runs itself, inside the command that reaches it. The flow calls it with `r = yield step(...)`.

        run: a plain function run(ctx, **kwargs), ctx a CodeContext and kwargs the call's keyword arguments. It returns
        a dict with `status` and the reply fields, or raises: StepFailed fails the call with its reason, any other
        exception fails it with the exception's type and message. reply, reads, writes and side_effects: as for step.
        """
        self._check_declaration(name, reads=reads, writes=writes)
        if not callable(run):
            raise TypeError(f'step {name!r}: run is {run!r}, not a plain function that returns the result')
        # A callable object is judged by its __call__.
        for test, kind in (
            (inspect.isgeneratorfunction, 'a generator function'),
            (inspect.iscoroutinefunction, 'a coroutine function'),
            (inspect.isasyncgenfunction, 'an async generator function'),
        ):
            if test(run) or test(type(run).__call__):
                raise TypeError(f'step {name!r}: run is {kind}, not a plain function that returns the result')
        reads, writes = list(reads), list(writes)
        _check_strings(name, 'reads', reads)
        _check_strings(name, 'writes', writes)
        if side_effects is not None:
            _check_strings(name, 'side_effects', [side_effects], empty_ok=True)
        log = CODE_LOG.format(step=name)
        if log in writes:
            raise ValueError(f"step {name!r}: writes {log}, the name of the call's own log")
        _check_reply_names(name, reply, RESERVED)
        step = CodeStep(name=name, run=run, reply=reply or {}, reads=reads, writes=writes, side_effects=side_effects)
        _check_reply_declaration(step)
        self.steps[name] = step
        return step

    def flow(self, function: FlowFunction) -> FlowFunction:
        """Marks the generator function main(ctx) that runs the flow; it returns end(...)."""
        if self.flow_fn is not None:
            raise ValueError(f'@rb.flow: {self.flow_fn.__name__} is already the flow; a runbook has one')
        if not inspect.isgeneratorfunction(function):
            raise TypeError(f'@rb.flow: {getattr(function, "__name__", function)} is not a generator function')
        self.flow_fn = function
        return function

    def is_output(self, name: str) -> bool:
        """Whether a step or a foreach writes files of this name, as against an input file under <run>."""
        return name.endswith('.index') or any(name in _writes(step) for step in self.steps.values())

    def _check_declaration(self, name: str, **collections: Iterable[Any]) -> None:
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError(f'step {name!r}: the name must be letters, digits, _ . -')
        if name in self.steps:
            raise ValueError(f'step {name!r} is already declared')
        for parameter, value in collections.items():
            if isinstance(value, str):
                raise TypeError(f'step {name!r}: {parameter} takes a collection, not a lone string')

    # ---------- check ----------

    def check(self) -> list[str]:
        """Problems in the declarations that can be found without running the flow."""
        if not self.steps:
            return ['no steps declared']
        problems: list[str] = []
        if 'repo' not in self.input_spec:
            problems.append("inputs: 'repo' is not declared")
        if self.flow_fn is None:
            problems.append('no flow: decorate the generator function of the flow with @rb.flow')
        for step in self.steps.values():
            if isinstance(step, HumanStep):
                problems += self._check_human(step)
            elif isinstance(step, Step):
                problems += self._check_step(step)
        agents = any(isinstance(step, Step) for step in self.steps.values())
        if agents and not os.path.exists(os.path.join(self.here, 'prompts', 'common.md')):
            problems.append('prompts/common.md does not exist')
        return problems

    def _check_human(self, step: HumanStep) -> list[str]:
        problems = []
        if not step.question:
            problems.append(f'step {step.name}: human step without a question')
        return problems

    def _check_step(self, step: Step) -> list[str]:
        n = step.name
        problems = []
        if not os.path.exists(os.path.join(self.here, step.prompt)):
            problems.append(f'step {n}: {step.prompt} does not exist')
        for item in step.inputs:
            if isinstance(item, str) and item not in self.input_spec:
                problems.append(f'step {n}: input {item!r} is not a declared run input')
        return problems

    def executors_text(self) -> list[str]:
        """The executors as flow.py declares them, and what the orchestrator does with a request for another model."""
        if not self.executors:
            return [TEXT['no_executors']]
        listed = [TEXT['executor'].format(name=e.name, description=e.description) for e in self.executors.values()]
        how = (TEXT[key] for key in ('executors_start', 'executors_whole', 'executors_every_launch', 'executors_rest'))
        return [*listed, *how]

    # ---------- commands ----------

    def _start(self, run_dir: str, args: list[str]) -> RunState:
        if os.path.exists(RunState.path(run_dir)):
            raise CommandError(
                f'{run_dir} holds a run. Use another run directory, or run me without a command to resume the run there.'
            )
        try:
            given = json.loads(args[0]) if args else {}
        except ValueError:
            given = None
        if not isinstance(given, dict):
            raise CommandError('start: inputs must be one JSON object')
        executors, executor_problems = _resolve_executors(self.executors, given.pop(EXECUTORS_KEY, {}))
        inputs, problems = _resolve_inputs(self.input_spec, given)
        if problems or executor_problems:
            raise CommandError('start: ' + '; '.join(problems + executor_problems))
        os.makedirs(run_dir, exist_ok=True)
        assert self._lock is not None
        self._lock.acquire()
        if os.path.exists(RunState.path(run_dir)):
            raise CommandError(f'{run_dir} holds a run, started by another command meanwhile.')
        state = RunState(
            runbook=os.path.basename(self.here), status='running', inputs=inputs, calls=[], executors=executors
        )
        ProgressLog(run_dir).create(state.runbook, inputs, executors)
        return state

    def _reply(self, run_dir: str, args: list[str]) -> RunState:
        label = args[0]
        raw, new_session, session_id = _reply_flags(args[1:])
        state = RunState.load(run_dir)
        record = state.find(label)
        _refuse_code(record, 'reply')
        if record.kind != 'step' or record.status != 'running':
            raise CommandError(f'call {label} is {record.status}, not running')
        labels = _by_label(state.calls)
        asked = _session_root(record, labels)
        if new_session and asked is None:
            raise CommandError(
                f'call {label} was launched as a new subagent: --new-session is for a step that was to continue or '
                'fork a session'
            )
        reply: dict[str, Any]
        reply, problem = _parse_reply(raw)
        if problem is None and reply['status'] == 'done':
            problem = _reply_problem(reply, _schema_fields(record.schema))
        log = ProgressLog(run_dir)
        if new_session and asked is not None and not record.new_session:
            record.new_session = True
            if record.session:
                # A fork that failed leaves its source alone: a tool can lack forks and still send it messages.
                labels[record.session].session_gone = True
                record.session = None
            how = 'continued' if record.continue_session else 'forked'
            log.append(f'{record.label}: ran as a new subagent, the session of {asked} could not be {how}')
        if session_id is not None:
            (labels[record.session] if record.session else record).session_id = session_id
        if problem:
            record.invalid_replies.append({'reply': raw, 'problem': problem})
            log.append(f'{record.label}: invalid reply ({problem}): {" ".join(raw.split())}')
            if len(record.invalid_replies) <= CORRECTIONS:
                self._correcting = (record, problem)
                log.append(f'{record.label}: its executor is asked to correct the reply')
                return state
            reply = {'status': 'failed', 'reason': f'invalid reply: {problem}'}
        log.append(self._record_reply(record, reply))
        return state

    def _record_reply(self, record: CallRecord, reply: dict[str, Any]) -> str:
        """Closes a launch with its checked reply, status included; returns its line for progress.md."""
        reply = dict(reply)
        status = reply.pop('status')
        record.reply = reply
        record.close(status)
        self._closed.add(record.label)
        missing: list[str] = []
        if status == 'done':
            # What the launch wrote: a declared file it did not write is not passed on as if it had.
            record.files = {name: path for name, path in record.writes.items() if os.path.isfile(path)}
            missing = [name for name in record.writes if name not in record.files]
        return _reply_line(record) + (f' (did not write {", ".join(missing)})' if missing else '')

    def _answer(self, run_dir: str, args: list[str]) -> RunState:
        label, answer = args[0], args[1]
        state = RunState.load(run_dir)
        record = state.find(label)
        if record.kind != 'human' or record.status != 'waiting':
            raise CommandError(f'call {label} is {record.status}, not waiting for the human')
        step = self.steps.get(record.step)
        if not isinstance(step, HumanStep):
            raise CommandError(f'`{label}` asks human step `{record.step}`, which flow.py does not declare')
        fields: dict[str, Any] = {}
        if step.reply:
            picked, fields = _parse_answer(answer, step)
            if not step.choices and len(args) < 3:
                raise CommandError("answer: a free-text step takes the human's words after the JSON object")
            answer = picked if step.choices else args[2]
        words = args[2] if len(args) > 2 else answer
        choice = step.match(answer)
        if choice is None:
            raise CommandError('answer must be one of: ' + ' | '.join(step.choices))
        record.reply = {'choice': choice, **fields}
        record.answer = words
        record.files = dict(record.writes)
        record.close('done')
        for path in record.files.values():
            with open(path, 'w', encoding='utf-8') as f:
                f.write(words.rstrip('\n') + '\n')
        log = ProgressLog(run_dir)
        log.append(
            f'{record.label}: answered: {choice}' + (f' {json.dumps(fields, ensure_ascii=False)}' if fields else '')
        )
        if words != choice:
            log.append(f'{record.label}: said: {words}')
        return state

    def _interrupted(self, run_dir: str, args: list[str]) -> RunState:
        label = args[0]
        state = RunState.load(run_dir)
        record = state.find(label)
        _refuse_code(record, 'interrupted')
        if record.kind != 'step' or record.status != 'running':
            raise CommandError(f'interrupted: call {label} is {record.status}; accepts only a running step')
        record.close('interrupted')
        self._closed.add(record.label)
        ProgressLog(run_dir).append(f'{record.label}: interrupted')
        return state

    def _relaunch(self, run_dir: str, args: list[str]) -> RunState:
        label = args[0]
        state = RunState.load(run_dir)
        record = state.find(label)
        asked = Replay(self, state, run_dir).run().asks
        # A running code call whose process is gone is asked about too, but it is closed by the advance that follows.
        if record.status in OPEN or not any(r is record for r in asked):
            raise CommandError(
                f'relaunch: call {label} is {record.status}; accepts only a step with side_effects that ended failed, '
                'blocked or interrupted and that the run asks the human about'
            )
        record.note = NOTE_RELAUNCHED
        ProgressLog(run_dir).append(f'{record.label}: {NOTE_RELAUNCHED}')
        return state

    def _log(self, run_dir: str, args: list[str]) -> RunState:
        state = RunState.load(run_dir)
        ProgressLog(run_dir).append('orchestrator: ' + ' '.join(args))
        return state

    def _resume(self, run_dir: str, args: list[str]) -> RunState:
        return RunState.load(run_dir)

    def _print_status(self, run_dir: str, args: list[str]) -> str:
        """The text status of `status [--tail N]`. Reads state.json and changes nothing, so it takes no lock."""
        tail = 0
        if args:
            if len(args) != 2 or args[0] != '--tail' or not re.fullmatch(r'[0-9]+', args[1]) or int(args[1]) < 1:
                raise CommandError(f'usage: flow.py <run> status {STATUS_USAGE}')
            tail = int(args[1])
        return status_text(run_dir, RunState.load(run_dir), _now(), tail)

    # ---------- advancing ----------

    def _advance(self, run_dir: str, state: RunState) -> list[str]:
        """Replays the run and commits what it proposes until nothing is left to open or close, then writes the
        records, their files and their log lines, and returns the lines to print.

        A replay drives the groups and items it opens in the same pass, and a group that fails there has already
        dropped the launches and questions inside it. So a command is one replay that opens and closes everything
        the command leads to, plus at most one more that finds nothing to do. A replay that proposes a code call
        commits the group and item records it opened, its updates and the first code call only, and runs that call
        before the next replay: each code call the command runs costs one more replay and one more save.
        """
        files = RunFiles(run_dir)
        opened: list[Proposal] = []
        withdrawn: list[CallRecord] = []
        schemas: dict[str, dict[str, Any]] = {}
        indexes: dict[str, list[dict[str, Any]]] = {}
        log: list[str] = []
        while True:
            replay = Replay(self, state, run_dir)
            plan = replay.run()
            code = next((p for p in plan.proposals if p.record.kind == 'code'), None)
            if not plan.proposals and not plan.updates:
                break
            # Launches and questions wait for a replay without code: if this process dies while the code runs, no
            # record says that a launch nobody made is running.
            proposals = plan.proposals
            if code is not None:
                proposals = [p for p in proposals if p.record.kind not in LAUNCH_KINDS] + [code]
            replay.check_sessions(proposals)
            started: list[str] = []
            for proposal in proposals:
                record = proposal.record
                record.started_at = utc_now()
                assert record.kind in LAUNCH_KINDS or record.position == len(state.calls)
                state.append(record)
                step = self.steps.get(record.step)
                if step is not None and record.kind in LAUNCH_KINDS:
                    record.writes = {name: files.path(record, name) for name in _writes(step)}
                if record.kind == 'code':
                    record.pid = os.getpid()
                    record.log = files.path(record, CODE_LOG.format(step=record.step))
                    started.append(f'{record.label}: started (pid {record.pid})')
                elif step is not None and record.kind in LAUNCH_KINDS:
                    opened.append(proposal)
                if record.kind == 'step' and record.schema is not None:
                    schemas[files.schema_path(record)] = record.schema
                    log.append(f'{record.label}: launched{_launched_how(record, replay.labels)}')
                elif record.kind == 'human':
                    log.append(f'{record.label}: asked: {proposal.question}')
            for update in plan.updates:
                record = update.record
                for key, value in update.changes.items():
                    setattr(record, key, value)
                if update.index is not None:
                    record.index = files.index_path(record)
                    indexes[record.index] = update.index
                record.close(update.status)
                if record.kind == 'human' and update.status == 'cancelled':
                    withdrawn.append(record)
                    log.append(f'{record.label}: cancelled')
                elif update.changes.get('note') == NOTE_CANCELLED:
                    if record.label not in self._closed:
                        withdrawn.append(record)
                    log.append(f'{record.label}: {NOTE_CANCELLED}')
                elif update.changes.get('note') == NOTE_OWNER_LOST:
                    self._closed.add(record.label)
                    log.append(f'{record.label}: interrupted ({NOTE_OWNER_LOST})')
                elif record.kind == 'code':
                    self._closed.add(record.label)
                    log.append(_reply_line(record))
            log += started
            if code is not None:
                self._write(run_dir, state, schemas, indexes, log)
                state = self._run_code(run_dir, state, code)
                # Nothing from before the reload is applied or printed: the records are found again by label.
                fresh = {record.label: record for record in state.calls}
                for proposal in opened:
                    proposal.record = fresh[proposal.record.label]
                withdrawn = [fresh[record.label] for record in withdrawn]
                if self._correcting:
                    self._correcting = (fresh[self._correcting[0].label], self._correcting[1])
        renderer = Renderer(self, run_dir, state)
        lines = [*renderer.correction(*self._correcting), ''] if self._correcting else []
        if withdrawn:
            lines += [*renderer.withdrawn(withdrawn), '']
        ended = False
        if plan.ending:
            running = [r for r in replay.latest.values() if r.status == 'running']
            if running:
                state.status = 'running'
                lines += renderer.wait_for_end(plan.ending, running)
            else:
                status = plan.ending.end.status
                if state.status != status:
                    log.append(f'end: {status} ({plan.ending.why})')
                state.status = status
                ended = True
                lines += renderer.ended(plan.ending, replay.substitute(plan.ending.end.report, plan.ending.scope))
        else:
            lines += renderer.pending(plan, opened)
            state.status = 'waiting_for_human' if plan.humans else 'running'
        self._write(run_dir, state, schemas, indexes, log)
        # After the write: the table links the files it made, such as the index of a foreach that ended just now.
        if ended:
            lines += ['', TEXT['final_table'], '', *final_table(run_dir, state, datetime.now(timezone.utc))]
        return lines

    @staticmethod
    def _write(
        run_dir: str,
        state: RunState,
        schemas: dict[str, dict[str, Any]],
        indexes: dict[str, list[dict[str, Any]]],
        log: list[str],
    ) -> None:
        """Writes the reply schemas, the indexes, the log lines and the state, and empties what it wrote."""
        text = state.serialize()
        for path, schema in schemas.items():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(schema, f, indent=2)
                f.write('\n')
        for path, rows in indexes.items():
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(rows, f, ensure_ascii=False, indent=2)
                f.write('\n')
        progress = ProgressLog(run_dir)
        for line in log:
            progress.append(line)
        state.save(run_dir, text)
        schemas.clear()
        indexes.clear()
        log.clear()

    def _run_code(self, run_dir: str, state: RunState, proposal: Proposal) -> RunState:
        """Runs a code call that is committed as running, with the lock released, then records its result in the
        state as it is now, and returns that state."""
        record, call, step = proposal.record, proposal.call, self.steps[proposal.record.step]
        assert isinstance(step, CodeStep) and call is not None and record.log is not None and self._lock is not None
        ctx = CodeContext(
            inputs=state.inputs,
            run=run_dir,
            reads={name: record.files_in.get(name) for name in step.reads if name != WORKING_TREE},
            writes=record.writes,
            item=proposal.item,
            log=record.log,
            attempt=record.attempt,
            address=record.id,
        )
        self._lock.release()
        try:
            reply = _run_function(step.run, ctx, call.inputs, record.schema)
        except Exception as e:
            # Raised around the function, such as by opening its log: recorded, not left running as if the process died.
            reply = {'status': 'failed', 'reason': _exception_reason(e)}
        self._lock.acquire()
        state = RunState.load(run_dir)
        current = next((r for r in state.calls if (r.id, r.attempt) == (record.id, record.attempt)), None)
        progress = ProgressLog(run_dir)
        if current is not None and current.status == 'running' and current.pid == os.getpid():
            progress.append(self._record_reply(current, reply))
        else:
            found = current.status if current is not None else 'missing'
            progress.append(f'{record.label}: result not recorded, the call is {found} in state.json')
        state.save(run_dir)
        return state

    # ---------- entry point ----------

    def main(self, argv: list[str] | None = None) -> int:
        """Run the command in argv (sys.argv by default); returns the exit code."""
        argv = sys.argv if argv is None else argv
        # Before Python 3.15 a pipe on Windows takes the ANSI code page, which has no marks of the status, such as ✓.
        if isinstance(sys.stdout, io.TextIOWrapper):
            sys.stdout.reconfigure(encoding='utf-8')
        if len(argv) < 2 or argv[1] in ('-h', '--help'):
            assert __doc__ is not None
            print(__doc__.strip())
            return 1
        if argv[1] == '--check':
            problems = self.check()
            print('\n'.join(problems) if problems else 'flow.py is consistent.')
            return 1 if problems else 0
        if argv[1] == '--executors':
            print('\n'.join(self.executors_text()))
            return 0
        run_dir = os.path.abspath(argv[1])
        try:
            if self.flow_fn is None:
                raise CommandError('no flow: decorate the generator function of the flow with @rb.flow')
            self._correcting, self._closed = None, set()
            if len(argv) > 2 and argv[2] == 'status':
                print(self._print_status(run_dir, argv[3:]))
                return 0
            name = argv[2] if len(argv) > 2 else None
            command = RESUME if name is None else COMMANDS.get(name)
            if command is None:
                raise CommandError(f'unknown command {name!r}')
            if argv[3:].count('-') > 1:
                raise CommandError(
                    'only one argument can be `-`: stdin is read once. Pass the other one quoted for the shell.'
                )
            args = [sys.stdin.read() if a == '-' else a for a in argv[3:]]
            too_many = command.max_args is not None and len(args) > command.max_args
            if len(args) < command.min_args or too_many:
                raise CommandError(f'usage: flow.py <run> {name} {command.usage}'.rstrip())
            self._lock = RunLock(run_dir)
            try:
                # start takes the lock once the directory exists; any other command needs a run, and does not leave
                # a state.lock in a directory that holds none.
                if name != 'start':
                    if not os.path.exists(RunState.path(run_dir)):
                        raise CommandError(f'{RunState.path(run_dir)}: not found')
                    self._lock.acquire()
                state = command.handler(self, run_dir, args)
                # What the command recorded is saved before the flow runs: if flow.py raises, the reply or the answer
                # is not lost, and running flow.py on the run again takes it from there.
                state.save(run_dir)
                lines = self._advance(run_dir, state)
            finally:
                self._lock.release()
            print('\n'.join(lines))
            return 0
        except CommandError as e:
            print(f'flow.py: {e}', file=sys.stderr)
            return 2
        except FlowError as e:
            print(
                f'flow.py: {e}. What you passed is recorded. This is a defect in flow.py: report it to the human and stop. '
                f'Once it is fixed, the run goes on with: {self.cmd} {shlex.quote(run_dir)}',
                file=sys.stderr,
            )
            return 2


def _launched_how(record: CallRecord, labels: dict[str, CallRecord]) -> str:
    """What a launch's line in progress.md says after `launched` when the flow asked for a session."""
    root = _session_root(record, labels)
    if root is None:
        return ''
    if record.new_session:
        return f' as a new subagent, the session of {root} takes no more messages'
    return f' into the session of {root}' if record.session else f' as a fork of the session of {root}'


def _reply_flags(args: list[str]) -> tuple[str, bool, str | None]:
    """The reply as passed, whether --new-session was given, and the id given with --session, from what follows the
    call in a reply command."""
    rest: list[str] = []
    new_session, session_id = False, None
    words = iter(args)
    for arg in words:
        if arg == '--new-session':
            new_session = True
        elif arg == '--session':
            session_id = next(words, '')
        else:
            rest.append(arg)
    bad_id = session_id is not None and (
        not session_id.strip() or session_id.startswith('--') or '\n' in session_id or '\r' in session_id
    )
    if len(rest) != 1 or bad_id:
        raise CommandError(f'usage: flow.py <run> reply {COMMANDS["reply"].usage}. --session takes a one-line id')
    return rest[0], new_session, session_id


def _check_strings(step: str, parameter: str, values: Iterable[Any], empty_ok: bool = False) -> None:
    """A declaration's names and texts are strings, and a name is not empty; anything else is refused here.

    An empty question or side_effects passes: --check reports the question, and '' means no side effects.
    """
    for value in values:
        if not isinstance(value, str) or (not value and not empty_ok):
            raise TypeError(f'step {step!r}: {parameter} takes strings, got {value!r}')


def _check_reply_names(step: str, reply: dict[str, Any] | None, reserved: tuple[str, ...]) -> None:
    for name in reply or {}:
        if name in reserved:
            raise ValueError(
                f'step {step!r}: reply field {name!r} is reserved: {", ".join(reserved)} are keys of the reply JSON'
            )


def _parse_reply(raw: str) -> tuple[dict[str, Any], str | None]:
    """The executor's JSON with the schema's nulls dropped, or what keeps it from being a reply."""
    try:
        reply = json.loads(raw)
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        return {}, 'not a JSON object'
    if not reply:
        return {}, 'the message has no JSON object'
    return _reply_fields(reply)


def _reply_fields(reply: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """A reply object with the schema's nulls dropped and a reason on a failure, or what keeps it from being a reply."""
    if 'status' not in reply:
        return {}, "no field 'status'"
    if reply['status'] not in REPLY_STATUSES:
        return {}, f"field 'status' must be one of {', '.join(REPLY_STATUSES)}, got {json.dumps(reply['status'])}"
    # The schema has every property required and the unused ones null: a done reply's null reason and a failed
    # reply's null fields are dropped, so what is recorded is what was said.
    done = reply['status'] == 'done'
    reply = {k: v for k, v in reply.items() if v is not None or (done and k != 'reason')}
    reason = reply.get('reason')
    if not done and not (isinstance(reason, str) and reason.strip()):
        reply['reason'] = NO_REASON
    return reply, None


def _reply_line(record: CallRecord) -> str:
    """The line progress.md gets for a closed launch: its label, then its status and reply as JSON."""
    return f'{record.label}: {json.dumps({"status": record.status, **(record.reply or {})}, ensure_ascii=False)}'


def _refuse_code(record: CallRecord, command: str) -> None:
    if record.kind == 'code':
        raise CommandError(
            f'{command}: call {record.label} is a code step; flow.py runs it itself, and closes it if its process is gone'
        )


def _is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def _flush(streams: Iterable[Any]) -> None:
    """Flushes each stream once; None and closed ones are passed over."""
    seen: set[int] = set()
    for stream in streams:
        if stream is None or stream.closed or id(stream) in seen:
            continue
        seen.add(id(stream))
        stream.flush()


def _run_function(
    run: Callable[..., Any], ctx: CodeContext, kwargs: dict[str, Any], schema: dict[str, Any] | None
) -> dict[str, Any]:
    """Calls the function of a code step and returns the reply to record, status included.

    Its stdin is at end of file, and its stdout and stderr go to the call's log, both the file descriptors its child
    processes inherit and sys.stdout and sys.stderr, so nothing it prints reaches the orchestrator. The descriptors,
    the streams and the working directory are restored after it, also when it raises KeyboardInterrupt, which is not
    caught: the process ends with its call still running. A SystemExit it raises, as a CLI's main does, fails the
    call like any other exception.
    """
    streams = sys.stdin, sys.stdout, sys.stderr
    cwd = os.getcwd()
    # A descriptor of 0-2 closed in this process gets /dev/null for the call, so the log and the saved copies do not
    # land on it, and is closed again after.
    closed = [fd for fd in (0, 1, 2) if not _is_open(fd)]
    for fd in closed:
        null = os.open(os.devnull, os.O_RDWR)
        if null != fd:
            os.dup2(null, fd)
            os.close(null)
    saved = [os.dup(fd) for fd in (0, 1, 2)]
    try:
        # A str that is not valid UTF-8, such as a file name read through surrogateescape, is escaped, not refused.
        with open(ctx.log, 'a', encoding='utf-8', errors='backslashreplace', buffering=1) as log:
            with open(os.devnull, encoding='utf-8') as devnull:
                _flush(streams[1:])
                os.dup2(devnull.fileno(), 0)
                os.dup2(log.fileno(), 1)
                os.dup2(log.fileno(), 2)
                sys.stdin, sys.stdout, sys.stderr = devnull, log, log
                try:
                    result: Any = run(ctx, **kwargs)
                except StepFailed as e:
                    status = e.status if e.status in ('failed', 'blocked') else 'failed'
                    result = {**e.reply, 'status': status, 'reason': _utf8(e.reason)}
                except (Exception, SystemExit) as e:
                    # The traceback from the function down, without the engine's own frame.
                    tb = e.__traceback__ and e.__traceback__.tb_next
                    log.write(''.join(traceback.format_exception(type(e), e, tb)))
                    return {'status': 'failed', 'reason': _exception_reason(e)}
                finally:
                    # What the function wrote to a stream it held before the call goes to the log, not to the
                    # orchestrator.
                    _flush((log, *streams[1:], sys.__stdout__, sys.__stderr__))
    finally:
        sys.stdin, sys.stdout, sys.stderr = streams
        for fd, copy_of_fd in zip((0, 1, 2), saved):
            os.dup2(copy_of_fd, fd)
            os.close(copy_of_fd)
        for fd in closed:
            os.close(fd)
        os.chdir(cwd)
    problem = _result_problem(result)
    if problem is None:
        reply, problem = _reply_fields(json.loads(json.dumps(result)))
        if problem is None and reply['status'] == 'done':
            problem = _reply_problem(reply, _schema_fields(schema))
        if problem is None:
            return reply
    return {'status': 'failed', 'reason': f'invalid result: {problem}'}


def _exception_reason(e: BaseException) -> str:
    """A failed call's reason for an exception: its type and its message on one line."""
    message = _utf8(' '.join(str(e).split()))
    return type(e).__name__ + (f': {message}' if message else '')


def _utf8(text: str) -> str:
    """The text with what UTF-8 cannot hold, such as a file name read through surrogateescape, as escapes."""
    return text.encode('utf-8', 'backslashreplace').decode('utf-8')


def _result_problem(result: Any) -> str | None:
    """What keeps a code step's result from being recorded as JSON as it is, if anything."""
    try:
        json.dumps(result, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as e:
        return str(e)
    # json.dumps turns the keys 1 and '1' both into '1', and keeps one of them.
    if not _is_json(result):
        return 'a key of a dict is not a string'
    if not isinstance(result, dict):
        return f'{type(result).__name__}, not a dict'
    # state.json and progress.md are UTF-8.
    try:
        json.dumps(result, ensure_ascii=False).encode('utf-8')
    except UnicodeEncodeError as e:
        return f'a string is not valid UTF-8: {e}'
    return None


def _reply_problem(reply: dict[str, Any], fields: dict[str, Any]) -> str | None:
    """What is wrong with a done reply against the declared reply fields, if anything."""
    for name, declared in fields.items():
        if name not in reply:
            return f'no field {name!r}'
        problem = _field_problem(name, reply[name], declared)
        if problem:
            return problem
    return None


JSON_TYPES = {
    bool: 'boolean',
    int: 'integer',
    float: 'number',
    str: 'string',
    list: 'array',
    dict: 'object',
    type(None): 'null',
}
PYTHON_TYPES: dict[str, Any] = {
    'boolean': bool,
    'integer': int,
    'number': (int, float),
    'string': str,
    'array': list,
    'object': dict,
    'null': type(None),
}


def _field_schema(declared: Any) -> dict[str, Any]:
    """The JSON Schema of a reply field: a Python type is shorthand for {'type': ...}."""
    return {'type': JSON_TYPES[declared]} if isinstance(declared, type) else dict(declared)


def _schema_fields(schema: dict[str, Any] | None) -> dict[str, Any]:
    """The reply fields of a recorded reply schema, each as its own schema, as reply_schema() wrote them."""
    properties = (schema or {}).get('properties', {})
    return {name: p['anyOf'][0] for name, p in properties.items() if name not in ('status', 'reason')}


def _type_names(schema: dict[str, Any]) -> list[str]:
    """The JSON type names a field's schema allows; empty when it names none."""
    wanted = schema.get('type', [])
    return [wanted] if isinstance(wanted, str) else list(wanted)


def _field_problem(name: str, value: Any, declared: Any) -> str | None:
    """Checks the value against the field's `type` only: the rest of its schema is for harnesses that enforce one."""
    names = _type_names(_field_schema(declared))
    if not names:
        return None
    for wanted in names:
        typ = PYTHON_TYPES[wanted]
        if isinstance(value, typ) and (typ is bool or not isinstance(value, bool)):
            return None
    return f'field {name!r} must be {" or ".join(names)}, got {json.dumps(value)}'


def _check_reply_declaration(step: AnyStep) -> None:
    problems = _reply_declaration_problems(step)
    if problems:
        raise TypeError(problems[0])


def _reply_declaration_problems(step: AnyStep) -> list[str]:
    problems = []
    for name, declared in step.reply.items():
        if not isinstance(declared, dict) and (not isinstance(declared, type) or declared not in JSON_TYPES):
            problems.append(
                f'step {step.name}: reply field {name!r} is {declared!r}, '
                f'neither a JSON type (bool, int, float, str, list, dict) nor a JSON Schema'
            )
        elif isinstance(declared, dict):
            wanted = declared.get('type', [])
            names = [wanted] if isinstance(wanted, str) else wanted
            known = isinstance(names, list) and all(isinstance(t, str) and t in PYTHON_TYPES for t in names)
            if not known or ('type' in declared and (not names or len(set(names)) < len(names))):
                problems.append(
                    f'step {step.name}: reply field {name!r} has type {wanted!r}, '
                    f'not a JSON type name or a list of different ones'
                )
            if _uses_refs(declared):
                problems.append(
                    f"step {step.name}: reply field {name!r} uses $ref or $defs; a field's schema stands alone"
                )
    return problems


def _uses_refs(schema: Any) -> bool:
    """Whether a schema, or a schema nested in it, has $ref or $defs. Property names and literal values are not schemas."""
    if not isinstance(schema, dict):
        return False
    if '$ref' in schema or '$defs' in schema:
        return True
    nested = [schema.get(k) for k in ('items', 'additionalProperties', 'not')]
    for k in ('anyOf', 'oneOf', 'allOf', 'prefixItems'):
        nested += schema[k] if isinstance(schema.get(k), list) else []
    if isinstance(schema.get('properties'), dict):
        nested += schema['properties'].values()
    return any(_uses_refs(s) for s in nested)


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    """The field's schema with null allowed next to its own values; the schema itself is left whole."""
    return {'anyOf': [schema, {'type': 'null'}]}


SCHEMA_ABOUT = (
    'With status done, every field but reason is set and reason is null. '
    'With failed or blocked, reason is one line and the other fields are null.'
)


def reply_schema(fields: dict[str, Any]) -> dict[str, Any]:
    """The JSON Schema of a step's reply.

    One closed object with every property required and the unused ones null: the form harnesses that hold a
    subagent to a schema accept. Which fields go with which status is in the description, and the engine checks it.
    """
    properties = {
        'status': {'type': 'string', 'enum': list(REPLY_STATUSES)},
        'reason': {'type': ['string', 'null']},
        **{name: _nullable(_field_schema(d)) for name, d in fields.items()},
    }
    return {
        'type': 'object',
        'description': SCHEMA_ABOUT,
        'properties': properties,
        'required': list(properties),
        'additionalProperties': False,
    }


def _parse_answer(raw: str, step: HumanStep) -> tuple[str, dict[str, Any]]:
    """The choice ('' for a free-text step) and the fields of an answer to a human step that declares reply fields."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise CommandError('answer: this step takes one JSON object, the choice as "choice" next to its fields')
    choice = data.pop('choice', None)
    if step.choices and not isinstance(choice, str):
        raise CommandError('answer: "choice" must be one of: ' + ' | '.join(step.choices))
    problems = [f'field {name!r} is not declared' for name in data if name not in step.reply]
    fields: dict[str, Any] = {}
    for name, declared in step.reply.items():
        if name in data:
            fields[name] = data[name]
            problems += filter(None, [_field_problem(name, data[name], declared)])
        else:
            fields[name] = _field_schema(declared).get('default')
    if problems:
        raise CommandError('answer: ' + '; '.join(problems))
    return (choice if step.choices else ''), fields


COMMANDS: dict[str, Command] = {
    'start': Command(Runbook._start, "['<inputs JSON>']", 0, 1),
    'reply': Command(Runbook._reply, "<call> [--new-session] [--session <id>] '<reply JSON>'", 2, 5),
    'answer': Command(Runbook._answer, "<call> '<choice or JSON object>' ['<verbatim words>' | -]", 2, 3),
    'interrupted': Command(Runbook._interrupted, '<call>', 1, 1),
    'relaunch': Command(Runbook._relaunch, '<call>', 1, 1),
    'log': Command(Runbook._log, "'<text>'", 1, None),
}
# `flow.py <run>`, without a command.
RESUME = Command(Runbook._resume, '', 0, 0)
STATUS_USAGE = '[--tail N]'
