"""
Methods for interacting with information Elodie caches about stored media.
"""

import atexit
import bisect
import contextlib
import errno
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time

from math import degrees, radians, cos, sqrt
from shutil import copyfile
from time import strftime

from elodie import constants
from elodie import log
from elodie import workers


#: The shared Db is written to disk after this many changes (added hashes or
#:  locations) or seconds, and at the end of a run. Writing hash.json for
#:  each file took seconds per file with hundreds of thousands of files in
#:  the library.
WRITE_EVERY_CHANGES = 100
WRITE_EVERY_SECONDS = 10

#: A periodic write waits for this many times the duration of the last one.
#:  With hundreds of thousands of files in the library a write takes longer
#:  than importing the files of WRITE_EVERY_CHANGES, most of the time of an
#:  import was spent on it.
WRITE_PAUSE = 20
#: Seconds, what was not written is lost when elodie is killed (kill -9).
MAXIMUM_WRITE_PAUSE = 60
#: Seconds, faster writes do not matter.
WRITE_IS_SLOW = 0.02

#: Files are read in blocks of this size for their checksum.
CHECKSUM_BLOCK_SIZE = 1024 * 1024

#: The radius of the earth in meters
EARTH_RADIUS = 6371000


class Stopped(Exception):
    """Reading a file was stopped by another thread."""


def checksum_of(file_path, blocksize=CHECKSUM_BLOCK_SIZE, stopped=None):
    """The SHA-256 of a file. It can be called in several threads at the same
    time.

    :param stopped: function which returns True when the result is not needed
        any more, Stopped is raised then
    :returns: str
    """
    hasher = hashlib.sha256()
    # One buffer which is filled again, without a copy of each block
    buffer = bytearray(blocksize)
    view = memoryview(buffer)
    with open(file_path, 'rb', buffering=0) as f:
        while True:
            size = f.readinto(view)
            if not size:
                return hasher.hexdigest()
            hasher.update(view[:size])
            if stopped is not None and stopped():
                raise Stopped()


def create_application_directory():
    """The folder of the databases, which contain the paths of the photos
    and where they were taken. Only the user can read a new one."""
    directory = constants.application_directory()
    if not os.path.exists(directory):
        os.makedirs(directory, mode=0o700)


#: The errors of a lock which another process holds.
LOCKED_ERRORS = (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES,
                 getattr(errno, 'EDEADLOCK', errno.EDEADLK))


def _try_lock(lock_file):
    """Try to lock a file.

    :returns: True if it is locked now, False if another process holds the
        lock, None if the file system does not support locks, i.e. some
        network shares.
    """
    try:
        if sys.platform == 'win32':
            import msvcrt
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as e:
        if e.errno in LOCKED_ERRORS:
            return False
        return None


def _sync_directory(directory):
    """Make a rename in a directory durable, the fsync of the file only
    covers its content. Not possible on Windows.
    """
    try:
        handle = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass
    finally:
        os.close(handle)


class Db:

    """A class for interacting with the JSON files created by Elodie.

    Each instance loads the databases from disk. Db.shared() is the one
    instance of a run, i.e. an import, which loads them once and writes them
    periodically.
    """

    #: The instance returned by Db.shared()
    _shared = None

    def __init__(self):
        # verify that the application directory (~/.elodie) exists,
        #   else create it
        create_application_directory()

        # A database which does not exist is created. One which exists is
        #  restored from its backup when it cannot be read (see _load()).
        restored = {}
        for name, path, empty in (('hash', constants.hash_db(), {}),
                                  ('location', constants.location_db(), [])):
            existed = os.path.isfile(path)
            if not existed:
                with open(path, 'a', encoding='utf-8'):
                    os.utime(path, None)
            data, restored[name] = self._load(path, empty, restore=existed)
            setattr(self, name + '_db', data)

        self.hash_db_path = constants.hash_db()
        self.location_db_path = constants.location_db()
        # Changes which are not written yet. They are counted where the data
        #  changes, not in update_hash_db(), so a change is also written at
        #  the end of a run which was interrupted before its update.
        # A restored database is written again
        self.pending_changes = {name: int(restored[name])
                                for name in ('hash', 'location')}
        # A monotonic clock, the time of the computer can jump
        self.last_write = {'hash': time.monotonic(),
                           'location': time.monotonic()}
        # Seconds the last periodic write took
        self.write_duration = {'hash': 0, 'location': 0}
        # Written periodically, without fsync, since the last durable write
        self.written_not_durable = {'hash': False, 'location': False}
        # The last durable version is kept as a backup before a periodic
        #  write replaces it, see _back_up()
        self.backed_up = {'hash': False, 'location': False}
        # Checksums by path, see move_hashes()
        self.paths = None
        # The locations by latitude, see get_location_name()
        self.location_index = []
        self.indexed_locations = None
        # The coordinates found for a name in this run, see
        #  geolocation.coordinates_by_name()
        self.coordinates_of_names = {}
        # Place names which were looked up ahead by position, see
        #  geolocation.look_up_ahead()
        self.places_ahead = {}
        # The threads which prepare files look at the locations as well
        self.location_lock = threading.RLock()

    @classmethod
    def shared(cls):
        """Get the Db of the run, which loads the databases once and writes
        them periodically instead of for each file. Its changes are written
        by flush_shared() at the end of the run or when elodie exits.

        :returns: Db
        """
        if (cls._shared is None or
                cls._shared.hash_db_path != constants.hash_db()):
            # The application directory changed, i.e. in tests
            cls.flush_shared()
            cls._shared = cls()
        return cls._shared

    @classmethod
    def flush_shared(cls):
        """Write the changes of the shared Db to disk.

        :returns: bool whether they were written
        """
        if cls._shared is None:
            return True
        try:
            cls._shared.flush()
            return True
        except OSError as e:
            log.error('Could not write the database of elodie: %s' % e)
            return False

    @classmethod
    @contextlib.contextmanager
    def lock(cls):
        """Lock the databases for a run which changes them, i.e. an import.
        The shared Db of a run holds them in memory and writes them
        periodically, a run at the same time would overwrite its changes.
        Another run waits until the lock is released.

        The databases are loaded after the lock is taken and written before
        it is released.
        """
        directory = constants.application_directory()
        create_application_directory()
        lock_file = open(os.path.join(directory, 'elodie.lock'), 'a', encoding='utf-8')
        try:
            locked = _try_lock(lock_file)
            if locked is False:
                print('Waiting for another elodie which uses %s to finish...'
                      % directory, file=sys.stderr, flush=True)
                while locked is False:
                    time.sleep(1)
                    locked = _try_lock(lock_file)
            if locked is None:
                log.error('Could not lock %s, the file system does not '
                          'support it. Do not run elodie twice at the same '
                          'time.' % directory)
            # Another run may have changed them
            cls.reset_shared()
            try:
                yield
            finally:
                cls.flush_shared()
        finally:
            # Closing it releases the lock
            lock_file.close()

    @classmethod
    def reset_shared(cls):
        """Write the changes of the shared Db and forget it."""
        cls.flush_shared()
        cls._shared = None

    def flush(self):
        """Write the databases with changes to disk, durably."""
        for name in ('hash', 'location'):
            if self.pending_changes[name] or self.written_not_durable[name]:
                self._update(name, periodically=False)

    @staticmethod
    def _read(path):
        """Read a database.

        :returns: its data, None if it is empty and False if it cannot be
            read
        """
        try:
            with open(path, encoding='utf-8') as f:
                content = f.read()
        except OSError:
            return False
        if not content.strip():
            return None
        try:
            return json.loads(content)
        except ValueError:
            return False

    @staticmethod
    def _load(path, empty, restore=True):
        """Load a database. One which cannot be read, i.e. after a crash
        while it was written by an older version, is moved aside so it is
        not overwritten and can be recovered.

        One which is empty or cannot be read, i.e. after a power failure
        during a periodic write which is not synced to the disk, is restored
        from its backup, the version of the end of the last run.

        :param bool restore: Restore it from its backup. A database which did
            not exist, i.e. was removed to start a new one, is not restored.
        :returns: tuple of its data and whether it was restored
        """
        data = Db._read(path)
        if data is not None and data is not False:
            return data, False

        backup = Db._read(path + '.bak') if restore else None
        restored = backup is not None and backup is not False
        if data is False:
            corrupt_path = '%s-corrupt-%s' % (
                path, strftime('%Y-%m-%d_%H-%M-%S'))
            os.replace(path, corrupt_path)
            log.error('Could not read %s, it was moved to %s%s' % (
                path, corrupt_path,
                '' if restored else ' and a new one is started'))
        if restored:
            log.error('%s was empty or could not be read, it was restored '
                      'from its backup %s.bak. The files imported after it '
                      'was written may be imported again.' % (path, path))
            return backup, True
        return empty, False

    @staticmethod
    def _write(path, data, durable=True):
        """Write a database to another file which then replaces it, so a
        write which is interrupted (i.e. Ctrl-C) does not corrupt it.

        :param bool durable: Also wait until it is on the disk (fsync) so it
            survives a power failure. That takes seconds for a large
            database, the periodic writes of a run skip it.
        """
        # Its own name, a write at the same time does not replace it
        handle, temporary_path = tempfile.mkstemp(
            dir=os.path.dirname(path), prefix=os.path.basename(path) + '.',
            suffix='.tmp')
        try:
            with os.fdopen(handle, 'w', encoding='utf-8') as f:
                json.dump(data, f)
                if durable:
                    f.flush()
                    os.fsync(f.fileno())
            # The permissions of the database, not the ones of mkstemp
            if os.path.exists(path):
                mode = stat.S_IMODE(os.stat(path).st_mode)
            else:
                umask = os.umask(0)
                os.umask(umask)
                mode = 0o666 & ~umask
            os.chmod(temporary_path, mode)
            os.replace(temporary_path, path)
            if durable:
                _sync_directory(os.path.dirname(path) or '.')
        except BaseException:
            if os.path.exists(temporary_path):
                os.remove(temporary_path)
            raise

    def add_hash(self, key, value, write=False):
        """Add a hash to the hash db.

        :param str key:
        :param str value:
        :param bool write: If true, write the hash db to disk.
        """
        self.hash_db[key] = value
        self.pending_changes['hash'] += 1
        if self.paths is not None:
            self.paths.setdefault(os.path.abspath(value), set()).add(key)
        if(write is True):
            self.update_hash_db()

    def move_hashes(self, old_path, new_path):
        """Change the path of all hashes of a file which was moved.

        :param str old_path:
        :param str new_path:
        """
        if self.paths is None:
            # Built once, looking through all hashes for each moved file is
            #  slow for a large library
            self.paths = {}
            for key, value in self.hash_db.items():
                self.paths.setdefault(os.path.abspath(value), set()).add(key)
        old_path = os.path.abspath(old_path)
        for key in self.paths.pop(old_path, set()):
            if os.path.abspath(self.hash_db.get(key, '')) == old_path:
                self.add_hash(key, new_path)

    def add_location(self, latitude, longitude, place, write=False):
        """Add a location to the database.

        :param float latitude: Latitude of the location.
        :param float longitude: Longitude of the location.
        :param str place: Name for the location.
        :param bool write: If true, write the location db to disk.
        """
        data = {}
        data['lat'] = latitude
        data['long'] = longitude
        data['name'] = place
        with self.location_lock:
            self.location_db.append(data)
        self.pending_changes['location'] += 1
        if(write is True):
            self.update_location_db()

    def backup_hash_db(self):
        """Backs up the hash db."""
        if os.path.isfile(constants.hash_db()):
            mask = strftime('%Y-%m-%d_%H-%M-%S')
            backup_file_name = '%s-%s' % (constants.hash_db(), mask)
            copyfile(constants.hash_db(), backup_file_name)
            return backup_file_name

    def check_hash(self, key):
        """Check whether a hash is present for the given key.

        :param str key:
        :returns: bool
        """
        return key in self.hash_db

    def checksum(self, file_path, blocksize=CHECKSUM_BLOCK_SIZE,
                 stopped=None):
        """Create a hash value for the given file.

        :param str file_path: Path to the file to create a hash for.
        :param int blocksize: Read blocks of this size from the file when
            creating the hash.
        :param stopped: See checksum_of()
        :returns: str
        """
        return checksum_of(file_path, blocksize, stopped)

    def checksums(self, file_paths):
        """The checksums of many files, several files are read at the same
        time (see elodie.workers).

        :returns: generator of tuples of the path, its checksum and the
            exception if it could not be read, in the order of the paths
        """
        stopped = threading.Event()
        return workers.ordered_map(
            lambda path: self.checksum(
                path, CHECKSUM_BLOCK_SIZE, stopped.is_set),
            file_paths, stopped)

    def get_hash(self, key):
        """Get the hash value for a given key.

        :param str key:
        :returns: str or None
        """
        if(self.check_hash(key) is True):
            return self.hash_db[key]
        return None

    def get_location_name(self, latitude, longitude, threshold_m):
        """Find a name for a location in the database.

        :param float latitude: Latitude of the location.
        :param float longitude: Longitude of the location.
        :param int threshold_m: Location in the database must be this close to
            the given latitude and longitude.
        :returns: str, or None if a matching location couldn't be found.
        """
        with self.location_lock:
            return self._get_location_name(latitude, longitude, threshold_m)

    def _get_location_name(self, latitude, longitude, threshold_m):
        # The closest location within the threshold. Only the ones whose
        #  latitude is close enough are looked at, an import does this for
        #  each photo. The distance is at least the one of the latitudes.
        index = self.get_location_index()
        margin = degrees(threshold_m / EARTH_RADIUS) * 1.001
        first = bisect.bisect_left(index, (latitude - margin,))
        last = bisect.bisect_right(index, (latitude + margin, len(index)))
        closest = None
        for _, position in index[first:last]:
            data = self.location_db[position]
            # As threshold is quite small use simple math
            # From http://stackoverflow.com/questions/15736995/how-can-i-quickly-estimate-the-distance-between-two-latitude-longitude-points
            # convert decimal degrees to radians

            lon1, lat1, lon2, lat2 = list(map(
                radians,
                [longitude, latitude, data['long'], data['lat']]
            ))

            x = (lon2 - lon1) * cos(0.5 * (lat2 + lat1))
            y = lat2 - lat1
            d = EARTH_RADIUS * sqrt(x * x + y * y)
            # The one which was added first if two are as close
            if d <= threshold_m and (
                    closest is None or (d, position) < closest):
                closest = (d, position)

        if closest is None:
            return None
        return self.location_db[closest[1]]['name']

    def get_location_index(self):
        """The latitude and the position in the location db of each location,
        sorted. Locations which were added since the last call are added.
        """
        if (self.indexed_locations is not self.location_db or
                len(self.location_index) > len(self.location_db)):
            # The location db was replaced
            self.indexed_locations = self.location_db
            self.location_index = []
        new = [(data['lat'], position) for position, data in
               enumerate(self.location_db[len(self.location_index):],
                         len(self.location_index))]
        if len(new) == 1:
            bisect.insort(self.location_index, new[0])
        elif new:
            self.location_index = sorted(self.location_index + new)
        return self.location_index

    def get_location_coordinates(self, name):
        """Get the latitude and longitude for a location.

        :param str name: Name of the location.
        :returns: tuple(float), or None if the location wasn't in the database.
        """
        for data in self.location_db:
            if data['name'] == name:
                return (data['lat'], data['long'])

        return None

    def all(self):
        """Generator to get all entries from self.hash_db

        :returns tuple(string)
        """
        yield from self.hash_db.items()

    def reset_hash_db(self):
        self.replace_hash_db({})

    def replace_hash_db(self, hash_db):
        """Replace all hashes, i.e. by the ones of generate-db.

        :param dict hash_db: Paths by checksum.
        """
        self.hash_db = hash_db
        self.paths = None
        self.pending_changes['hash'] += 1

    def update_hash_db(self, periodically=False):
        """Write the hash db to disk.

        :param bool periodically: Only write it after WRITE_EVERY_CHANGES
            changes or WRITE_EVERY_SECONDS seconds, flush() writes the rest.
        """
        self._update('hash', periodically)

    def update_location_db(self, periodically=False):
        """Write the location db to disk.

        :param bool periodically: See update_hash_db().
        """
        self._update('location', periodically)

    def _update(self, name, periodically):
        if constants.dry_run:
            # What would be written is reported once, at the end of a run
            if not periodically and self.pending_changes[name]:
                database = self.hash_db if name == 'hash' else self.location_db
                print(f"[DRY-RUN] Would update {name} database with "
                      f"{len(database)} entries")
                self.pending_changes[name] = 0
            return

        if (periodically and
                self.pending_changes[name] < WRITE_EVERY_CHANGES and
                time.monotonic() - self.last_write[name] <
                WRITE_EVERY_SECONDS):
            return
        duration = self.write_duration[name]
        if (periodically and duration > WRITE_IS_SLOW and
                time.monotonic() - self.last_write[name] <
                min(WRITE_PAUSE * duration, MAXIMUM_WRITE_PAUSE)):
            return

        # The periodic writes are atomic, only the last one of a run (see
        #  flush()) is durable too since fsync takes seconds for a large
        #  database.
        durable = not periodically
        path = self.hash_db_path if name == 'hash' else self.location_db_path
        if not durable and not self.backed_up[name]:
            self._back_up(path)
            self.backed_up[name] = True
        started = time.monotonic()
        if name == 'hash':
            self._write(path, self.hash_db, durable)
        else:
            self._write(path, self.location_db, durable)
        self.pending_changes[name] = 0
        self.last_write[name] = time.monotonic()
        if not durable:
            self.write_duration[name] = self.last_write[name] - started
        self.written_not_durable[name] = not durable
        if durable:
            # The next periodic write keeps this version as the backup
            self.backed_up[name] = False

    @staticmethod
    def _back_up(path):
        """Keep the durable version of a database as <path>.bak before the
        periodic writes of a run replace it. Those are not synced to the
        disk, after a power failure the database can be empty or damaged
        on some file systems. A hard link keeps the version without copying
        it, the new versions are written to other files.
        """
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            return
        backup = path + '.bak'
        temporary_path = backup + '.tmp'
        if os.path.exists(temporary_path):
            os.remove(temporary_path)
        try:
            os.link(path, temporary_path)
        except OSError:
            # i.e. exFAT has no hard links
            copyfile(path, temporary_path)
        os.replace(temporary_path, backup)
        _sync_directory(os.path.dirname(path) or '.')


# The changes of the shared Db are written when elodie exits without
#  flush_shared(), i.e. after an error or Ctrl+C.
atexit.register(Db.flush_shared)
