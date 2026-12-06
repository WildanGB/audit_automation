"""
Which report the current thread is working on.

In single-file mode there is one report at a time, so the checklist (review.py), the run log (runlog.current())
and the current step (messages.step()) can each keep one global value. A batch reads one report on a background
thread while it files another on the worker thread (or on the Firefox thread), so each thread needs to know
which report's checklist, run and step it is adding to. context.job() binds them to the current thread:

    with context.job(tag=job.id, run=run, collector=review.Collector(job.id)):
        ...                       # review.add(), runlog.current(), messages.step() act on this report
    firefox_step = context.wrap(step)   # runs step on another thread with this same binding

With nothing bound, every module falls back to its global state, so single-file mode is unchanged.

A binding is one shared object: wrap() hands the same object to the other thread, so a step recorded on the
Firefox thread is the step the worker thread sees when it explains an error.

This module imports none of the app's modules (they import it), and it must stay out of the Stop tracer's
module list (app_gui.OWN_MODULES): a Stop raised half-way through restoring a binding would leave the thread
bound to the wrong report.
"""
import contextlib
import functools
import threading
from typing import Any, Callable, Iterator

DEFAULT_STEP = "starting"

# Attribute set on an exception as it leaves a binding: the step that was in progress when it happened
_STEP_ATTR = "_sijilat_step"

_local = threading.local()


class Binding:
    """The per-report state bound to a thread: tag (the report's id), run, collector and current step."""

    __slots__ = ("tag", "run", "collector", "step")

    def __init__(self, tag: str | None = None, run: Any = None, collector: Any = None, step: str = DEFAULT_STEP):
        self.tag = tag
        self.run = run
        self.collector = collector
        self.step = step

    def __repr__(self) -> str:
        return f"Binding(tag={self.tag!r}, step={self.step!r})"


def _stack() -> list:
    """This thread's bindings, innermost last. None on the stack means 'explicitly nothing bound'."""
    stack = getattr(_local, "stack", None)
    if stack is None:
        stack = _local.stack = []
    return stack


def current() -> Binding | None:
    """The binding of the current thread, or None (single-file mode, or a thread outside any report)."""
    stack = _stack()
    return stack[-1] if stack else None


@contextlib.contextmanager
def _bound(binding: Binding | None) -> Iterator[Binding | None]:
    """
    Pushes binding for the duration and always restores the thread's previous one. The stack is cut back to its
    old length rather than popped, so the previous binding comes back even if something inside left extra
    entries. An error leaving the binding is labelled with the step it happened in (see error_step).
    """
    stack = _stack()
    depth = len(stack)
    stack.append(binding)
    try:
        yield binding
    except Exception as e:
        if binding is not None:
            _label(e, binding.step)
        raise
    finally:
        del stack[depth:]


def _label(error: BaseException, step: str) -> None:
    """Remembers the step on the error (once: the innermost binding knows best)."""
    if getattr(error, _STEP_ATTR, None) is not None:
        return
    try:
        setattr(error, _STEP_ATTR, step)
    except (AttributeError, TypeError):
        pass  # an exception type that takes no attributes: explain() falls back to the thread's step


def job(tag: str | None = None, run: Any = None, collector: Any = None):
    """
    Binds the per-report state to the CURRENT thread for the duration; restores the previous binding after.

    Fields left as None are taken from the binding already in force on this thread (if any), so the filer can
    add its run inside the batch's job(tag=..., collector=...) without repeating the rest. A fresh binding's
    step starts as the enclosing binding's step (or DEFAULT_STEP).
    """
    outer = current()
    if outer is not None:
        binding = Binding(tag if tag is not None else outer.tag,
                          run if run is not None else outer.run,
                          collector if collector is not None else outer.collector,
                          outer.step)
    else:
        binding = Binding(tag, run, collector)
    return _bound(binding)


def current_tag() -> str | None:
    """The tag of the report this thread is working on, or None. Listeners call this to know which report."""
    b = current()
    return b.tag if b else None


def current_run() -> Any:
    """The run bound to this thread, or None (runlog.current() then falls back to its global run)."""
    b = current()
    return b.run if b else None


def current_collector() -> Any:
    """The checklist bound to this thread, or None (review.py then uses its default checklist)."""
    b = current()
    return b.collector if b else None


def current_step() -> str | None:
    """The step recorded in this thread's binding, or None when nothing is bound (messages uses its global)."""
    b = current()
    return b.step if b else None


def set_step(description: str) -> bool:
    """Records the step in this thread's binding. False when nothing is bound (the caller keeps it globally)."""
    b = current()
    if b is None:
        return False
    b.step = description
    return True


def error_step(error: BaseException) -> str | None:
    """
    The step an error happened in, if it passed out of a binding (or an error it was raised from did).
    Lets messages.explain() name the right step even when it is called after the report's binding has ended.
    """
    seen: list[BaseException] = []
    while error is not None and error not in seen and len(seen) < 6:
        step = getattr(error, _STEP_ATTR, None)
        if step is not None:
            return step
        seen.append(error)
        error = error.__cause__ or error.__context__
    return None


def wrap(fn: Callable) -> Callable:
    """
    Captures the current thread's binding now and returns a function that runs fn with that same binding on
    whatever thread calls it (used for steps run on the Firefox thread). The very same binding object is used,
    so steps recorded there are seen here. If nothing is bound now, fn runs with nothing bound.
    """
    captured = current()

    @functools.wraps(fn)
    def bound(*args, **kwargs):
        with _bound(captured):
            return fn(*args, **kwargs)

    return bound
