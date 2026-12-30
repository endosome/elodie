"""
Prepare the next files of an import while the current one is imported.

Most of the time of an import is spent on waiting for ExifTool, which reads a
file and writes its copy, and on the checksums of both. Threads do that ahead
for the next files, each with an ExifTool process of its own.

Everything which depends on the other files is still done by the main thread
for one file after the other, in the same order: whether a file is a duplicate,
its name, the plugins, the databases and the trash. So the result is the same
as without this module.

What was prepared is only a suggestion. The copy is written to a hidden folder
in the library and the main thread moves it to its place if the source did not
change since and exactly the same tags would be written. Otherwise, or after
any problem, the file is imported as if it had not been prepared, and problems
are reported then.
"""

import os
import shutil
import tempfile
import threading
import time

from concurrent.futures import ThreadPoolExecutor
from stat import S_IMODE, S_IWUSR

from elodie import constants
from elodie import geolocation
from elodie import log
from elodie import workers
from elodie.external.pyexiftool import ExifTool
from elodie.localstorage import checksum_of, Db
from elodie.media.media import Media
from elodie.media.photo import Photo
from elodie.repair import is_unwritable

#: Starting the ExifTool processes takes longer than importing a few files.
MINIMUM_FILES = 8
FILES_PER_WORKER = 4

#: Files prepared ahead per worker.
WINDOW_PER_WORKER = 4
#: Bytes of the files prepared ahead, for large videos. One file is always
#:  prepared.
WINDOW_BYTES = 2 * 1024 ** 3

STAGING_PREFIX = '.elodie-staging-'
STAGING_SUFFIX = '.elodie-tmp'
#: Seconds after which the folder of a killed import is removed.
STAGING_MAXIMUM_AGE = 24 * 60 * 60


def signature_of(path):
    """What changes when a file is changed. The time of the change (ctime)
    cannot be set back like the modification time.

    :returns: tuple or None if the file does not exist
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns,
            stat.st_ctime_ns)


class Prepared:
    """What is known about a file which will be imported."""

    def __init__(self, source):
        self.source = source
        self.signature = signature_of(source)
        #: Media object with the changes of the import, deferred
        self.media = None
        self.checksum = None
        #: Messages to print when the file is imported
        self.messages = []
        #: The finished copy, the tags which were written to it and its
        #:  checksum
        self.copy_path = None
        self.tags = None
        self.copy_checksum = None

    def is_current(self):
        """Whether the source did not change since it was read."""
        return (self.signature is not None and
                signature_of(self.source) == self.signature)

    def discard(self):
        """Remove the copy if it was not used."""
        path, self.copy_path = self.copy_path, None
        if path is not None:
            _remove(path)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


class Prefetcher:
    """Prepares files in threads, to use with ``with``.

    :param list files: Paths in the order in which they are imported.
    :param prepare_media: function which returns the media object of a path
        with the changes of the import, None if it cannot be imported.
    :param FileSystem filesystem:
    :param str destination: Folder of the library.
    :param bool allow_duplicates: Also copy files which are in the library.
    :param int minimum_files: Prepare them from this number of files on,
        MINIMUM_FILES by default.
    """

    def __init__(self, files, prepare_media, filesystem, destination,
                 allow_duplicates=False, minimum_files=None):
        self.files = files
        self.prepare_media = prepare_media
        self.filesystem = filesystem
        self.destination = destination
        self.allow_duplicates = allow_duplicates
        self.workers = 0
        if len(files) >= (minimum_files or MINIMUM_FILES):
            self.workers = min(workers.count(),
                               max(1, len(files) // FILES_PER_WORKER))
        self.executor = None
        self.exiftools = []
        self.stopped = threading.Event()
        #: Futures by absolute path
        self.futures = {}
        self.sizes = {}
        #: Videos which were prepared with a photo, by the path of it
        self.companions = {}
        # Of the files copied in this run, of two with the same content the
        #  second one is a duplicate
        self.lock = threading.Lock()
        self.copied_checksums = set()
        #: Places which were looked up, about one km apart
        self.places = set()
        self.staging = None
        self.staging_failed = False
        self.created_destination = False
        self.copies = 0

    def __enter__(self):
        if self.workers:
            self._start()
        return self

    def _start(self):
        self._remove_old_staging()
        # Loaded here, not by all threads at the same time
        self.hash_db = Db.shared().hash_db
        self.uses_locations = self.filesystem.uses_locations()
        # Started by this thread: on Linux ExifTool exits with the thread
        #  which started it
        for _ in range(self.workers):
            exiftool = ExifTool().another()
            exiftool.start()
            self.exiftools.append(exiftool)
        waiting = list(self.exiftools)
        self.executor = ThreadPoolExecutor(
            self.workers, thread_name_prefix='elodie-prefetch',
            initializer=lambda: waiting.pop().use_in_thread())
        self.filesystem.prefetcher = self

    def __exit__(self, exception_type, exception, traceback):
        if self.executor is None:
            return
        self.filesystem.prefetcher = None
        self.stopped.set()
        if exception_type is not None:
            # i.e. Ctrl+C, do not wait for the copy of a large video
            for exiftool in self.exiftools:
                exiftool.abort()
        self.executor.shutdown(wait=True, cancel_futures=True)
        for exiftool in self.exiftools:
            exiftool.terminate()
        self.futures = {}
        if self.staging is not None:
            shutil.rmtree(self.staging, ignore_errors=True)
            if self.created_destination:
                try:
                    os.rmdir(self.destination)
                except OSError:
                    pass  # It has files now

    def advance(self, position):
        """Prepare the files from this position in the list on."""
        if self.executor is None:
            return
        end = position + self.workers * WINDOW_PER_WORKER
        for path in self.files[position:end]:
            if sum(self.sizes.values()) > WINDOW_BYTES:
                return
            key = os.path.abspath(path)
            if (key in self.futures or
                    key in self.filesystem.live_photo_videos):
                continue
            self._submit(path, key)
            # The video of a Live Photo is imported with its photo
            for video in self.filesystem.get_live_photo_candidates(path):
                video_key = os.path.abspath(video)
                if (video_key not in self.futures and
                        video_key not in self.filesystem.live_photo_videos):
                    self._submit(video, video_key, companion=True)
                    self.companions.setdefault(key, []).append(video_key)

    def _submit(self, path, key, companion=False):
        try:
            self.sizes[key] = os.path.getsize(path)
        except OSError:
            self.sizes[key] = 0
        self.futures[key] = self.executor.submit(
            self._prepare, path, companion)

    def peek(self, path):
        """What was prepared for a file, which take() still returns.

        :returns: Prepared or None
        """
        future = self.futures.get(os.path.abspath(path))
        return future.result() if future is not None else None

    def take(self, path):
        """What was prepared for a file. It is returned once, the caller
        calls discard() when it is done with it.

        :returns: Prepared or None
        """
        key = os.path.abspath(path)
        self.sizes.pop(key, None)
        future = self.futures.pop(key, None)
        return future.result() if future is not None else None

    def finish(self, path):
        """Forget what was prepared for a file and was not used, i.e. for a
        video with the name of a photo which is not the one of a Live Photo.
        It is prepared again when it is its turn."""
        key = os.path.abspath(path)
        for unused in [key] + self.companions.pop(key, []):
            self.sizes.pop(unused, None)
            future = self.futures.pop(unused, None)
            if future is not None and not future.cancel():
                future.add_done_callback(_discard_result)

    def _prepare(self, path, companion):
        """Runs in a thread.

        :returns: Prepared, None if the file is imported without it
        """
        if self.stopped.is_set():
            return None
        prepared = Prepared(path)
        try:
            with log.capture() as messages:
                prepared.media = self.prepare_media(path)
                # Other files (text) are read in no time
                if (not isinstance(prepared.media, Media) or
                        not prepared.media.is_valid()):
                    return None
                prepared.messages = list(messages)
                prepared.checksum = checksum_of(
                    path, stopped=self.stopped.is_set)
                if self._needs_copy(prepared, companion):
                    self._copy(prepared)
                if self.uses_locations:
                    self._look_up_place(prepared.media)
        except Exception:
            # The main thread tries it again and reports the problem
            prepared.discard()
            return None
        if self.stopped.is_set():
            prepared.discard()
            return None
        return prepared

    def _look_up_place(self, media):
        metadata = media.get_metadata()
        latitude, longitude = metadata['latitude'], metadata['longitude']
        if latitude is None or longitude is None:
            return
        place = (round(latitude, 2), round(longitude, 2))
        with self.lock:
            if place in self.places:
                return
            self.places.add(place)
        geolocation.look_up_ahead(latitude, longitude)

    def _needs_copy(self, prepared, companion):
        if constants.dry_run:
            return False
        media = prepared.media
        if companion and self.filesystem.get_content_identifier(media) is None:
            # Not the video of a Live Photo
            return False
        if (isinstance(media, Photo) and
                self.filesystem.has_read_problem(media)):
            # It is repaired
            return False
        if self.allow_duplicates:
            return True
        known = self.hash_db.get(prepared.checksum)
        if known is not None and os.path.isfile(known):
            return False
        with self.lock:
            if prepared.checksum in self.copied_checksums:
                return False
            self.copied_checksums.add(prepared.checksum)
        return True

    def _copy(self, prepared):
        """Write the copy of a file with its tags in one step. Copying it and
        writing the tags to the copy writes the whole file twice.
        """
        tags, complete = self.filesystem.get_tags_of_copy(
            prepared.media, prepared.source, prepared.checksum)
        if not complete or (tags and is_unwritable(prepared.source)):
            return
        path = self._get_staging_path()
        if path is None:
            return
        try:
            if tags:
                written = ExifTool().set_tags_batch(
                    tags, [prepared.source], output=path)
                if not Media.output_was_written(written):
                    raise OSError('ExifTool did not write the copy')
            else:
                shutil.copyfile(prepared.source, path)
            # The permissions of the source, like a copy has
            os.chmod(path, S_IMODE(os.stat(prepared.source).st_mode) | S_IWUSR)
            checksum = checksum_of(path, stopped=self.stopped.is_set)
        except BaseException:
            _remove(path)
            raise
        prepared.copy_path = path
        prepared.tags = tags
        prepared.copy_checksum = checksum

    def _get_staging_path(self):
        """Path for a copy, in the library so it can be moved to its place
        without copying it again."""
        with self.lock:
            if self.staging is None and not self.staging_failed:
                try:
                    if not os.path.isdir(self.destination):
                        os.makedirs(self.destination)
                        self.created_destination = True
                    self.staging = tempfile.mkdtemp(
                        prefix=STAGING_PREFIX, dir=self.destination)
                except OSError:
                    # i.e. no permission, reported for each file
                    self.staging_failed = True
            if self.staging is None:
                return None
            self.copies += 1
            return os.path.join(self.staging, '%d%s' % (
                self.copies, STAGING_SUFFIX))

    def _remove_old_staging(self):
        """Remove the folders of imports which were killed. Only old ones
        with nothing but our temporary files in them, another import into the
        same library with other databases may use one."""
        try:
            entries = [entry for entry in os.scandir(self.destination)
                       if entry.name.startswith(STAGING_PREFIX) and
                       entry.is_dir(follow_symlinks=False)]
        except OSError:
            return
        for entry in entries:
            try:
                if time.time() - entry.stat().st_mtime < STAGING_MAXIMUM_AGE:
                    continue
                names = os.listdir(entry.path)
                if constants.dry_run or not all(
                        STAGING_SUFFIX in name for name in names):
                    continue
                for name in names:
                    os.remove(os.path.join(entry.path, name))
                os.rmdir(entry.path)
            except OSError:
                pass


def _discard_result(future):
    if not future.cancelled() and future.exception() is None:
        prepared = future.result()
        if prepared is not None:
            prepared.discard()
