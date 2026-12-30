"""
How many files are read at the same time, and doing it in order.
"""

import os

from collections import deque
from concurrent.futures import ThreadPoolExecutor

from elodie import log
from elodie.config import load_config

#: More do not make it faster: reading, writing and hashing files is limited
#:  by the disk and the memory then.
DEFAULT_WORKERS = 4

#: Set by --workers
workers = None


def available_cpus():
    try:
        # Less than cpu_count() in a container with --cpuset-cpus
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count() or 1


def count():
    """The number of files which are read at the same time: --workers,
    ELODIE_WORKERS, workers in the [Performance] section of config.ini or as
    many as there are CPUs, at most DEFAULT_WORKERS. With 0 a file is only
    read after the previous one is done.

    :returns: int
    """
    if workers is not None:
        return max(0, workers)
    config = load_config()
    for value in (os.environ.get('ELODIE_WORKERS'),
                  config['Performance'].get('workers')
                  if 'Performance' in config else None):
        if value is None or not value.strip():
            continue
        try:
            return max(0, int(value))
        except ValueError:
            log.error('The number of workers must be a number, not %s' % value)
    return min(DEFAULT_WORKERS, available_cpus())


def ordered_map(function, items, stopped=None, initializer=None):
    """Call a function for each item in threads and yield the results in the
    order of the items. Only a few items are taken ahead.

    :param threading.Event stopped: Set when the results are not needed any
        more, i.e. after Ctrl+C.
    :param initializer: Called in each thread before its first item, not if
        there are no threads.
    :returns: generator of tuples of the item, the result and the exception
        (None if there was none)
    """
    threads = count()
    if threads < 2:
        for item in items:
            try:
                result, error = function(item), None
            except Exception as e:
                result, error = None, e
            yield item, result, error
        return

    executor = ThreadPoolExecutor(threads, initializer=initializer)
    pending = deque()
    items = iter(items)

    def take_next():
        for item in items:
            pending.append((item, executor.submit(function, item)))
            return

    try:
        for _ in range(threads * 4):
            take_next()
        while pending:
            item, future = pending.popleft()
            error = future.exception()
            if error is not None and not isinstance(error, Exception):
                # i.e. KeyboardInterrupt
                raise error
            result = None if error else future.result()
            take_next()
            yield item, result, error
    finally:
        if stopped is not None:
            stopped.set()
        executor.shutdown(wait=True, cancel_futures=True)
