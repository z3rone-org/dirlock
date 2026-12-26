import os
import json
import uuid
import socket
import signal
import time
import atexit
import shutil
import threading
import logging

log = logging.getLogger(__name__)

"""
This module provides a directory-based locking mechanism.
It allows for acquiring and releasing locks using directories,
which can be useful in scenarios where file-based based
operations can not be done atomically (e.g.
distributed or cluster filesystem)

The DirLock class provides methods to acquire and release locks,
and it supports context management for easy usage.

It also handles cleanup of locks on program exit or signal interrupts.
"""


# keep a list of currently acquired locks
# so these can be cleaned up on exit
_allActiveLocks = set()

# Track heartbeat observations per lock_dir for clock-sync-independent staleness.
# lock_dir -> (heartbeat_value, first_observed_monotonic). This lets the waiter
# measure how long a heartbeat value has been unchanged using its own clock,
# without comparing the holder's wall-clock timestamp to its own.
_heartbeat_tracker = {}

# we don't want to miss the original handler
try:
    original_sigint_handler = signal.getsignal(signal.SIGINT)
except Exception: 
        pass

try:
    original_sigterm_handler = signal.getsignal(signal.SIGTERM)
except Exception: 
        pass


# function to clean up all active locks
def _clean_locks():
    global _allActiveLocks
    # Create a copy to avoid "Set changed size during iteration" error
    locks_to_release = list(_allActiveLocks)
    for dl in locks_to_release:
        try:
            dl.release()
        except Exception as e:
            log.info(f'Error releasing lock {dl.lock_dir}: {e}')


def handle_sigint_cleanup(signum, frame):
    """
    Handle SIGINT (Ctrl+C) cleanup.
    This function is called when a SIGINT signal is received.
    It cleans up all active locks and calls the original signal handler if it exists.
    """
    global original_sigint_handler
    _clean_locks()
    if original_sigint_handler is not None:
        # restore the original handler 
        if callable(original_sigint_handler):
            original_sigint_handler(signum, frame)
        else:
            signal.signal(signal.SIGINT, original_sigint_handler)
            # and re-raise the signal
            os.kill(os.getpid(), signal.SIGINT)


def handle_sigterm_cleanup(signum, frame):
    """
    Handle SIGTERM cleanup.
    This function is called when a SIGTERM signal is received.
    It cleans up all active locks and calls the original signal handler if it exists.
    """
    global original_sigterm_handler
    _clean_locks()
    if original_sigterm_handler is not None:
        # restore the original handler
        if callable(original_sigterm_handler):
            original_sigterm_handler(signum, frame)
        else:
            signal.signal(signal.SIGTERM, original_sigterm_handler)
            # and re-raise the signal
            os.kill(os.getpid(), signal.SIGTERM)


# normal exit clean up
atexit.register(_clean_locks)

try:
    # ctrl+c cleanup
    signal.signal(signal.SIGINT, handle_sigint_cleanup)
except Exception:
    pass

try:
    # sigterm cleanup
    signal.signal(signal.SIGTERM, handle_sigterm_cleanup)
except Exception:
    pass


def _age(path):
    """Seconds since path was modified, None if it does not exist."""
    try:
        return time.time() - os.stat(path).st_mtime
    except (FileNotFoundError, OSError):
        return None


def _owner_age(lock_dir):
    """
    Seconds since the heartbeat value last changed, measured with the waiter's
    own monotonic clock. This avoids clock-sync issues between nodes: we do not
    compare the holder's time.time() to the waiter's time.time(). Instead we
    track how long the same heartbeat value has been observed.
    """
    owner = _read_owner(lock_dir)
    if owner is None:
        return None
    token = owner.get('token')
    if token is None:
        return None

    heartbeat_file = os.path.join(lock_dir, f'heartbeat.{token}')
    try:
        with open(heartbeat_file) as f:
            current_value = f.read().strip()
    except (FileNotFoundError, OSError):
        return None

    if not current_value:
        return None

    now = time.monotonic()
    last_value, first_seen = _heartbeat_tracker.get(lock_dir, (None, None))

    if current_value == last_value and first_seen is not None:
        return now - first_seen

    # First observation or value changed: reset the tracker
    _heartbeat_tracker[lock_dir] = (current_value, now)
    return 0.0


def _lock_age(lock_dir):
    """Seconds since the last heartbeat. Uses waiter's own clock for staleness,
    with filesystem mtime as fallback."""
    age = _owner_age(lock_dir)
    if age is not None:
        return age
    # Fall back to filesystem mtime if no heartbeat file exists yet
    age = _age(os.path.join(lock_dir, 'heartbeat'))
    if age is None:
        age = _age(lock_dir)
    return age


def _read_owner(lock_dir):
    try:
        with open(os.path.join(lock_dir, 'owner.json')) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError, OSError):
        return None


def _describe(owner):
    text = f"host {owner.get('host')}, pid {owner.get('pid')}"
    return text


class LockHeldError(Exception):
    """The lock is held by a live job and cannot be taken over."""


class DirLock:
    default_retry_interval: float = 0.1
    default_stale_seconds: float = 600
    default_heartbeat_seconds: float = 60
    default_takeover_stale_seconds: float = 60

    def __init__(self,
                 lock_dir: str,
                 retry_interval: float = None,
                 timeout_interval: float = -1,
                 stale_seconds: float = None,
                 heartbeat_seconds: float = None,
                 takeover_stale_seconds: float = None):
        """
        Initialize the DirLock.

        Args:
            lock_dir (str): Path to the lock directory.
            retry_interval (float): Time to wait before retrying (in seconds).
            timeout_interval (float): Timeout
            stale_seconds (float): Seconds after which a lock is considered stale and
                may be taken over. Defaults to DirLock.default_stale_seconds.
            heartbeat_seconds (float): How often the heartbeat is refreshed. Defaults to
                DirLock.default_heartbeat_seconds.
            takeover_stale_seconds (float): Seconds after which a stale takeover guard
                is considered abandoned. Defaults to DirLock.default_takeover_stale_seconds.
        """
        self.lock_dir = os.path.abspath(str(lock_dir))
        self.timeout_interval = timeout_interval

        if retry_interval is None:
            self.retry_interval = DirLock.default_retry_interval
        else:
            self.retry_interval = retry_interval

        if stale_seconds is None:
            self.stale_seconds = DirLock.default_stale_seconds
        else:
            self.stale_seconds = stale_seconds

        if heartbeat_seconds is None:
            self.heartbeat_seconds = DirLock.default_heartbeat_seconds
        else:
            self.heartbeat_seconds = heartbeat_seconds

        if takeover_stale_seconds is None:
            self.takeover_stale_seconds = DirLock.default_takeover_stale_seconds
        else:
            self.takeover_stale_seconds = takeover_stale_seconds
        self.acquired = False
        self.token = None
        self._stop = threading.Event()
        self._thread = None

    def _owner_info(self):
        """
        Return a dict describing the owner of this lock: token, hostname, pid,
        and the start time. The heartbeat is tracked in a separate per-token file.
        """
        return {
            'token': self.token,
            'host': socket.gethostname(),
            'pid': os.getpid(),
            'started': time.strftime('%Y-%m-%d %H:%M:%S'),
        }

    def _write_owner(self):
        """
        Atomically write owner.json inside the lock directory.
        """
        tmp = f'{self.lock_dir}/owner.json.{self.token}.tmp'
        with open(tmp, 'w') as f:
            json.dump(self._owner_info(), f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, f'{self.lock_dir}/owner.json')

    def _touch(self):
        # Refresh the heartbeat in a per-token file. On cluster filesystems
        # (e.g. BeeGFS) mtime is unreliable, so we write the holder's timestamp
        # into the file content. We do NOT rewrite owner.json here, which avoids
        # a TOCTOU race where a stalled job could overwrite a new owner's owner.json.
        # Guard against a TOCTOU race: if another job has taken over the lock
        # between verify() and here, we must not touch its heartbeat file.
        current = _read_owner(self.lock_dir)
        if current is None or current.get('token') != self.token:
            raise LockOwnerError(f'Lock {self.lock_dir} is no longer owned by this job')
        heartbeat_file = os.path.join(self.lock_dir, f'heartbeat.{self.token}')
        tmp = f'{heartbeat_file}.{self.token}.tmp'
        with open(tmp, 'w') as f:
            f.write(str(time.time()))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, heartbeat_file)

    def _held_message(self, age):
        owner = _read_owner(self.lock_dir)
        holder = _describe(owner) if owner else 'unknown job'
        return (f'The lock is held by another job ({holder}), last heartbeat '
                f'{age:.0f} seconds ago.')

    def _remove(self, path, reason):
        # rename first: renaming is atomic, removing a directory with files in it is not
        renamed = f'{path}.{reason}-{self.token}'
        os.replace(path, renamed)
        shutil.rmtree(renamed, ignore_errors=True)

    def _take_over_stale(self):
        # only one job may take over a stale lock: otherwise one job could remove the lock that
        # another job has just taken over
        guard = self.lock_dir + '.takeover'
        try:
            os.mkdir(guard)
        except FileExistsError:
            age = _age(guard)
            if age is None or age < self.takeover_stale_seconds:  # Fix #4
                raise LockHeldError(f'Another job is taking over the lock {self.lock_dir} right now')
            # a job died while taking over the lock: atomically claim the stale guard
            claimed = guard + f'.claimed-{uuid.uuid4().hex}'  # Fix #6
            try:
                os.replace(guard, claimed)
            except FileNotFoundError:
                raise LockHeldError(f'Another job is taking over the lock {self.lock_dir} right now')
            try:
                os.rmdir(claimed)
            except OSError:
                log.info(f'Could not remove stale takeover guard {claimed}')
            try:
                os.mkdir(guard)
            except FileExistsError:
                # Another job created a guard between our claim and re-create
                try:
                    os.replace(claimed, guard)  # restore
                except OSError:
                    pass
                raise LockHeldError(f'Another job is taking over the lock {self.lock_dir} right now')
        try:
            age = _lock_age(self.lock_dir)
            if age is None:  # Fix #3: lock dir disappeared, try to create it
                try:
                    os.mkdir(self.lock_dir)
                except FileExistsError:
                    raise LockHeldError(self._held_message(0))
                return
            if age < self.stale_seconds:
                raise LockHeldError(self._held_message(age))
            owner = _read_owner(self.lock_dir)
            log.info(f'Taking over stale lock {self.lock_dir} (last heartbeat {age / 60:.0f} minutes '
                f'ago, {_describe(owner) if owner else "no owner information"})')
            # Fix #2: Refuse takeover of a non-lock directory (no valid owner.json)
            if owner is None or 'token' not in owner:
                raise LockHeldError(f'Lock {self.lock_dir} has no valid owner information')
            expected_token = owner['token']
            # Rename the stale lock directory out of the way
            renamed = f'{self.lock_dir}.stale-{self.token}'
            try:
                os.replace(self.lock_dir, renamed)
            except FileNotFoundError:
                raise LockHeldError(f'Lock {self.lock_dir} was released while we were taking over')
            try:
                # Fix #5: Verify the moved directory has the expected owner token
                removed_owner = _read_owner(renamed)
                if removed_owner is None or removed_owner.get('token') != expected_token:
                    # Someone else's lock - restore it
                    try:
                        os.replace(renamed, self.lock_dir)
                    except OSError:
                        pass
                    raise LockHeldError(f'Lock {self.lock_dir} changed hands during takeover')
            finally:
                shutil.rmtree(renamed, ignore_errors=True)
            try:
                os.mkdir(self.lock_dir)
            except FileExistsError:
                # a new job got the lock between removing the stale one and now
                raise LockHeldError(self._held_message(_lock_age(self.lock_dir) or 0))
        finally:
            try:
                os.rmdir(guard)
            except FileNotFoundError:
                pass  # Fix #6: guard may have been removed by another process

    def start_heartbeat(self, on_lost=None):
        """
        Touch the heartbeat file regularly in a background thread.

        :param on_lost: called (in the heartbeat thread) when the lock was taken over.
            If None, a default handler that logs is used.
        """
        if on_lost is None:
            on_lost = lambda: log.info(f'Lock {self.lock_dir} was taken over')

        # Clear the stop event so a reused DirLock can start a fresh heartbeat
        self._stop.clear()

        def run():
            while not self._stop.wait(self.heartbeat_seconds):
                try:
                    self.verify()
                    self._touch()
                except LockOwnerError as e:
                    log.info(str(e))
                    try:
                        on_lost()
                    except Exception:
                        log.exception('on_lost() callback raised an exception')
                    return
                except OSError as e:
                    log.info(f'Could not update the heartbeat of the lock {self.lock_dir}: {e}')

        if self._thread is not None and self._thread.is_alive():
            return  # Already running

        self._thread = threading.Thread(target=run, name='dirlock-heartbeat', daemon=True)
        self._thread.start()

    def stop_heartbeat(self):
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()
        self._thread = None

    def acquire(self):
        """
        Acquire the lock by following the directory-based lock mechanism.
        """
        global _allActiveLocks
        start_time = time.monotonic()

        while True:
            try:
                os.mkdir(self.lock_dir)
                break
            except FileExistsError:
                try:
                    self._take_over_stale()
                    break
                except LockHeldError:
                    pass

            if self.timeout_interval >= 0.0:
                if time.monotonic() - start_time > self.timeout_interval:
                    raise LockTimeoutException()

            # If the lock directory exists, retry
            time.sleep(self.retry_interval)

        # Fix #13: New token per acquire (avoids NFS stale-file issues on reuse)
        self.token = uuid.uuid4().hex
        try:
            self.acquired = True
            _allActiveLocks.add(self)
            self._write_owner()
            self._touch()
            self.start_heartbeat()  # Fix #1: start heartbeat automatically
            log.info(f'Acquired lock {self.lock_dir}')
        except BaseException:
            # Fix #9: On any failure (disk full, SIGTERM, etc.), clean up the
            # lock directory so other jobs are not blocked for STALE_SECONDS.
            self.acquired = False
            _allActiveLocks.discard(self)
            try:
                os.rmdir(self.lock_dir)
            except OSError:
                pass
            raise

    def release(self):
        """
        Release the lock if it is held by this instance.
        """
        self.stop_heartbeat()
        if not self.acquired:
            return

        try:
            self.verify()
        except LockOwnerError as e:
            log.info(f'{e} Not removing the lock.')
            return

        # Fix #10: Set acquired=False only after the lock is removed or
        # confirmed lost, so a failed release can be retried.
        try:
            self._remove(self.lock_dir, 'released')
            _allActiveLocks.discard(self)
        except FileNotFoundError:
            pass
        finally:
            self.acquired = False
        log.info(f'Released lock {self.lock_dir}')

    def verify(self):
        """
        Verify that this instance still owns the lock.

        Reads owner.json from the lock directory and raises LockOwnerError if the
        file is missing or its token does not match this instance's token.
        """
        try:
            with open(f'{self.lock_dir}/owner.json') as f:
                owner = json.load(f)
        except FileNotFoundError:
            raise LockOwnerError(f'Lock {self.lock_dir} has no owner.json')
        except json.JSONDecodeError:
            raise LockOwnerError(f'Lock {self.lock_dir} has corrupted owner.json')
        if owner.get('token') != self.token:
            raise LockOwnerError(
                f'Lock {self.lock_dir} is owned by a different token '
                f'({owner.get("token")})')

    def __enter__(self):
        """
        Context management entry point.
        """
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        """
        Context management exit point.
        """
        self.release()


class LockTimeoutException(Exception):
    def __init__(self, message="acquiring lock timed out"):
        super().__init__(message)


class LockOwnerError(Exception):
    pass

