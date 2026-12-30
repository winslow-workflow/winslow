import json
import math

from winslow.util import safe_repr


class WinslowException(Exception):
    """The root of each exception that winslow raises intentionally."""


class WinslowError(WinslowException):
    """A defect or an unexpected outcome. The clean-error path of the CLI catches
    this and exits with a message."""


class TaskSignal(WinslowException):
    """Flow control. A task hook raises it and the status handlers of the runner
    consume it. A signal that escapes the runner is a defect and stops the
    program. The CLI does not handle it.

    context is optional structured data beside the message: a dict of JSON
    values. The task outcome carries it as signal_context, so a client reads
    the data and does not parse the message (see TaskOutcome)."""

    def __init__(self, *args, context=None):
        super().__init__(*args)
        self.context = signal_context(context)


class MisconfigurationError(WinslowError):
    pass


class LoginRequiredError(MisconfigurationError):
    """The server refused a connection that carried no credential."""


# The served reads encode a context as JSON. These limits keep each accepted
# context inside the limits of the encoders: 64 bits for an int, and a nesting
# depth below the limit of the wire codec.
_CONTEXT_INT_BITS = 64
_CONTEXT_DEPTH = 64
_CONTEXT_TYPES = (
    "a signal context holds str, int, finite float, bool, None, list and dict "
    "values - convert the value to one of these types first."
)


def signal_context(context):
    """Return a JSON copy of the context of a task signal, or None for no
    context. Each method that takes a context calls this at once, so the error
    names the line of the author. The copy holds plain values, so a later
    change of the source value does not reach the record."""
    if context is None:
        return None
    if not isinstance(context, dict):
        raise MisconfigurationError(
            f"The context of a task signal must be a dict, got "
            f"{type(context).__name__} - pass context={{'name': value}}."
        )
    copy = json_data(context, "context")
    from winslow.conf import settings

    size = len(json.dumps(copy, ensure_ascii=False).encode("utf-8"))
    if size > settings.SIGNAL_CONTEXT_SIZE_BYTES:
        raise MisconfigurationError(
            f"The context of a task signal is {size} bytes as JSON, and "
            f"SIGNAL_CONTEXT_SIZE_BYTES allows {settings.SIGNAL_CONTEXT_SIZE_BYTES} - "
            f"keep a summary in the context, for example a count and the first "
            f"items, and write the full data to a file."
        )
    return copy


def json_data(value, path):
    """Return a JSON copy of the value, with the same checks as a signal
    context and no size cap. path names the value in an error."""
    return _json_value(value, path, _CONTEXT_DEPTH)


def _json_text(text, path):
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise MisconfigurationError(
            f"{path} holds text that UTF-8 cannot encode ({text!a:.80}) - remove "
            f"the unpaired surrogate, for example with "
            f"text.encode('utf-8', 'replace').decode()."
        ) from None
    # A plain str, so a str subclass such as an enum member does not reach
    # the record.
    return str.__str__(text)


def _json_value(value, path, depth):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _json_text(value, path)
    if isinstance(value, int):
        if value.bit_length() > _CONTEXT_INT_BITS:
            raise MisconfigurationError(
                f"{path} is an int of {value.bit_length()} bits, and a signal "
                f"context holds an int of {_CONTEXT_INT_BITS} bits at most - pass "
                f"str(value)."
            )
        return int(value)
    if isinstance(value, float) and math.isfinite(value):
        return float(value)
    if isinstance(value, (list, tuple, dict)) and not depth:
        raise MisconfigurationError(
            f"{safe_repr(path)} is nested deeper than {_CONTEXT_DEPTH} levels, or it "
            f"contains itself - flatten the context."
        )
    if isinstance(value, (list, tuple)):
        return [
            _json_value(item, f"{path}[{i}]", depth - 1) for i, item in enumerate(value)
        ]
    if isinstance(value, dict):
        key = next((key for key in value if not isinstance(key, str)), None)
        if key is not None:
            raise MisconfigurationError(
                f"{path} has the key {safe_repr(key)}, a {type(key).__name__} - a "
                f"key of a signal context must be a str, for example "
                f"{safe_repr(str(key))!r}."
            )
        return {
            _json_text(key, path): _json_value(item, f"{path}[{key!r:.80}]", depth - 1)
            for key, item in value.items()
        }
    raise MisconfigurationError(
        f"{path} is {safe_repr(value)}, a {type(value).__name__}, which is not "
        f"JSON data - {_CONTEXT_TYPES}"
    )


class ReviewCycleError(WinslowError):
    """A review file cannot be read as a review, or a review method refuses its
    call (see Producer and Reviewer). A raise in a hook ends the task in
    ERROR."""


class InitializationError(WinslowError):
    """A workflow did not start. Its should_be_initialized gate refused, or an
    initialization invariant is broken. This is a sibling of
    MisconfigurationError, which reports bad input, and not a subclass. A caller
    can thus catch "does not initialize" and "the input is wrong" separately."""


class EligibilityError(WinslowError):
    """The is_eligible hook of a task raised an error. Eligibility selects the
    tasks that run, so a gate with a defect aborts the run. The framework does not
    estimate the shape of the workflow."""


class SessionEndingError(WinslowError):
    """A batch was refused, because its session accepts no more work. The session
    is ending or has ended, and the store is released or is about to be
    released."""


class RequestError(WinslowError):
    """A session port read the server or the session refused: an unknown key,
    an ended session, a bad query. Both transports raise it, so one catch site
    serves both modes (see winslow.client.base). detail can carry a server
    traceback for the error modal."""

    def __init__(self, reason, detail=None):
        super().__init__(reason)
        self.detail = detail


class CredentialRefused(WinslowError):
    """A credential the chain refuses (see winslow.serve.auth). The message
    is the reason, and it reaches the client in the refusal."""


class ParameterizationError(WinslowError):
    def __init__(self, msg, task_kls=None):
        if task_kls:
            msg = f"Parameterization failure for class {task_kls.__name__}: " + msg
        super().__init__(msg)


class RegistrationError(WinslowError):
    pass


class IdentityKeyCollisionError(WinslowError):
    """Two live tasks resolve to one identity key (see TaskIndex). The key
    digests the parameter reprs, so two parameter sets with one repr collide."""


class PluginError(WinslowError):
    """A plugin or a filter is wrong: a clash of a command or a name, a replace
    that is not possible, or enable and disable lists that contradict each other.
    This is different from MisconfigurationError, which reports a setup problem
    with no relation to an extension."""


class CyclicalDependencyError(WinslowError):
    def __init__(self, tasks):

        # Add the first item at the end, to make the message more clear.
        if tasks[0] != tasks[-1]:
            tasks = tasks + [tasks[0]]

        ctx = " ==> ".join(repr(task) for task in tasks)
        error_msg = f"Cyclical dependency found: {ctx}"
        super().__init__(error_msg)


class CacheReentrancyError(WinslowError):
    """A cache loader re-entered a field that its own thread computes: an
    undeclared read cycle or a loader invalidation, which would deadlock."""


class SerializationError(WinslowError):
    """A storage backend cannot serialize a value. The write is strict on
    purpose: a silent coercion would make a persisted record lossy."""


class DeserializationError(WinslowError):
    """A storage backend cannot decode a stored record. JsonFileStorage catches
    its own and serves a cold miss; a custom layer can let it propagate."""


class StorageError(WinslowError):
    """A storage operation failed on one or more tiers. `tiers` carries the
    label of each failing tier (see ComposedStorage)."""

    def __init__(self, message, tiers=None):
        super().__init__(message)
        self.tiers = tuple(tiers) if tiers else ()


class IllegalTaskOutcomeError(WinslowError):
    """A task hook raised a TaskSignal that is not legal for the step that it ran
    in, for example skip outside eligibility. It is raised on the reraise_errors
    path, so what escapes is a defect. A signal handler upstream must never accept
    it as legal flow control."""


class TaskSkip(TaskSignal):
    """
    Raise this to mark a task as ineligible for the current workflow and config.

    Shortcut: task.skip and task.skip_if.
    """


class TaskBlock(TaskSignal):
    """
    Raise this when a procedure cannot run because of a constraint.

    Shortcut: task.block and task.block_if.
    """


class TaskFailure(TaskSignal):
    """
    Raise this to mark the success check of a task as a failure. The alternative
    is to return False from check.

    Shortcut: task.fail and task.fail_if.
    """


class ConstraintRejection(TaskSignal):
    """
    A constraint raises this from apply to reject its task with a reason. The
    task converts it into the task signal of the list that holds the
    constraint, with the same text.

    Shortcut: constraint.reject and constraint.reject_if.
    """


def rejection_direction(where):
    """The direction for a ConstraintRejection that no constraint list converted:
    a hook called the apply of a constraint itself."""
    return (
        f"a constraint rejection is converted only for a constraint declared in "
        f"{where} - declare the constraint there, or raise the task signal of the "
        f"hook."
    )


class TaskActionRequired(TaskSignal):
    """
    Raise this from check to pause the task and to request a manual action. The
    task status becomes ACTION_REQUIRED. It stays there until the user starts a
    check again, and check then runs one more time.

    Shortcut: task.require_action.
    """


def error_text(exc):
    """Return the type and the message of the exception as one line, for a
    result that reports a fault in place of raising it."""
    return ": ".join(filter(None, (type(exc).__name__, str(exc))))
