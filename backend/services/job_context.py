"""Carry the initiating actor into a worker without leaking between jobs."""
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from functools import partial

ACTOR: ContextVar[dict | None] = ContextVar('cad_actor', default=None)

_CURRENT = object()


def _run(actor, function, *args):
    token = ACTOR.set(dict(actor) if actor else None)
    try:
        return function(*args)
    finally:
        ACTOR.reset(token)


def submit(pool, function, *args, actor=_CURRENT):
    # Resumable jobs supply their persisted creator explicitly. Polling a job
    # must never transfer ownership to the person who reopened the page.
    if actor is _CURRENT:
        actor = ACTOR.get()
    actor_copy = dict(actor) if actor else None
    wrapped = partial(_run, actor_copy, function)
    try:
        return pool.submit(wrapped, *args)
    except RuntimeError as exc:
        if 'shutdown' not in str(exc).lower() and 'cannot schedule' not in str(exc).lower():
            raise
        fut = Future()
        if not fut.set_running_or_notify_cancel():
            return fut

        def _thread_runner():
            try:
                res = wrapped(*args)
            except BaseException as err:
                fut.set_exception(err)
            else:
                fut.set_result(res)

        t = threading.Thread(target=_thread_runner, daemon=True)
        t.start()
        return fut
