#!/usr/bin/env python

import os
import re
import shutil
import functools
import signal
import sys
import time as clock
import traceback
from datetime import datetime

import click
from send2trash import send2trash

# Verify that external dependencies are present first, so the user gets a
# more user-friendly error instead of an ImportError traceback.
from elodie.dependencies import verify_dependencies
if not verify_dependencies():
    sys.exit(1)

from elodie import auto_albums
from elodie import constants
from elodie import folder_albums
from elodie import geolocation
from elodie import log
from elodie import workers
from elodie.compatability import _decode
from elodie.config import load_config
from elodie.filesystem import FileSystem
from elodie.localstorage import Db
from elodie.media.base import get_all_subclasses, is_apple_double
from elodie.media.media import Media
# Not used here, but get_all_subclasses() only finds imported classes
from elodie.media.text import Text  # noqa: F401
from elodie.media.audio import Audio  # noqa: F401
from elodie.media.photo import Photo
from elodie.media.video import Video
from elodie.repair import is_unwritable, repair
from elodie.plugins.plugins import Plugins
from elodie.result import Result
from elodie.external.pyexiftool import ExifTool, file_argument, has_line_break
from elodie.prefetch import Prefetcher
from elodie.dependencies import get_exiftool

FILESYSTEM = FileSystem()

#: Name of the edited picture of an iPhone's photo, IMG_E1234.HEIC
EDITED_PICTURE = re.compile(r'IMG_E(\d+)\.[^.]+$', re.IGNORECASE)


def with_database_lock(command):
    """Run a command which changes the databases while no other run does,
    see Db.lock().
    """
    @functools.wraps(command)
    def locked(*args, **kwargs):
        with Db.lock():
            return command(*args, **kwargs)
    return locked


def _set_workers(context, parameter, value):
    workers.workers = value


workers_option = click.option(
    '--workers', type=click.IntRange(min=0), callback=_set_workers,
    expose_value=False,
    help='Read this many files at the same time. The default is the one of config.ini or up to %d, try 1 on a hard disk, 0 reads one file after the other.' % workers.DEFAULT_WORKERS)


TIME_FORMATS = ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d')


def get_auto_albums_config():
    """The [AutoAlbums] settings of config.ini, None when the feature is off
    (no section, or no screenshots_album).
    """
    config = load_config()
    if not config or 'AutoAlbums' not in config:
        return None
    return auto_albums.AutoAlbumsConfig.from_section(config['AutoAlbums'])


def apply_auto_albums(media, path, config):
    """Give the file the albums of the automatic rules, once.

    :returns: the plan (merged albums or None, marker), None if the file
        needs nothing
    """
    if config is None or not isinstance(media, Media):
        # A text file has none of the metadata of the rules
        return None
    plan = auto_albums.plan(media.get_exiftool_attributes() or {}, config, path)
    if plan is None:
        return None
    if not media.set_auto_albums(*plan):
        log.error('Failed to set the automatic album of %s' % path)
        return None
    return plan


def prepare_media(_file, album_from_folder=False, location=None, time=None,
                  media=None):
    """The media object of a file to import, with the changes to its metadata.

    Nothing is written, and it does not depend on the other files: it is also
    called by the threads which prepare the next files (elodie.prefetch).

    :returns: Media or None if the file cannot be imported
    """
    if media is None:
        media = Media.get_class_by_file(_file, get_all_subclasses())
    if not media:
        log.warn('Not a supported file (%s)' % _file)
        log.all('{"source":"%s", "error_msg":"Not a supported file"}' % _file)
        return None
    if not can_be_given_to_exiftool(media, _file):
        return None

    # Changes to the metadata are written to the copy of the file and not
    #  to the source which should not be modified. gh-533
    media.defer_writes()

    if album_from_folder:
        media.set_album_from_folder()

    # The rules of [AutoAlbums] add their album to the albums of the file
    apply_auto_albums(media, _file, get_auto_albums_config())

    take_metadata_of_original(media, _file)

    # Apply location and time updates if provided
    if location and not update_location(media, _file, location):
        return None
    if time and not update_time(media, _file, time):
        return None
    return media


def take_metadata_of_original(media, _file):
    """Give an edited picture of an iPhone (IMG_E1234.HEIC) which has no date
    the date and the location of its original (IMG_1234.HEIC) in the same
    folder. The pictures of some edits, i.e. a drawing or a Live Photo set to
    Bounce, have no metadata: they got the date of the file, which is the one
    of the edit in the time zone of the computer.
    """
    directory, name = os.path.split(_file)
    match = EDITED_PICTURE.match(name)
    if (match is None or not isinstance(media, Photo) or
            not media.is_valid() or
            media.get_exif_date_taken()[0] is not None):
        return
    original_name = 'img_' + match.group(1)
    try:
        names = sorted(os.listdir(directory or '.'))
    except OSError:
        return
    for other in names:
        if os.path.splitext(other)[0].lower() != original_name:
            continue
        original = Media.get_class_by_file(
            os.path.join(directory, other), get_all_subclasses())
        if not isinstance(original, Photo) or not original.is_valid():
            continue
        date_taken = original.get_exif_date_taken()[0]
        if date_taken is None:
            continue
        media.set_date_taken(datetime(*date_taken[:6]))
        position = [original.get_coordinate(t)
                    for t in ('latitude', 'longitude')]
        if None not in position and media.get_coordinate('latitude') is None:
            media.set_location(*position)
        return


def can_be_given_to_exiftool(media, path):
    """ExifTool reads its arguments one per line, a name with a line break
    could contain any option (some of them run code)."""
    if isinstance(media, Media) and has_line_break(path):
        log.error('Skipping %r, the name of the file or of its folder '
                  'contains a line break. Rename it.' % path)
        return False
    return True


def import_file(_file, destination, album_from_folder, trash,
                allow_duplicates, location=None, time=None, dest_path=None,
                media=None):
    """Set file metadata and move it to destination.

    :param str dest_path: Import the file to this path instead of the one
        from its metadata, i.e. the video of a Live Photo next to its photo.
    :param media: Media object of the file which read its metadata already,
        i.e. the video of a Live Photo.
    """
    _file = _decode(_file)
    prepared = None
    if FILESYSTEM.prefetcher is not None:
        prepared = FILESYSTEM.prefetcher.take(_file)
    try:
        return _import_file(
            _file, destination, album_from_folder, trash, allow_duplicates,
            location, time, dest_path, media, prepared)
    finally:
        if prepared is not None:
            prepared.discard()


def _import_file(_file, destination, album_from_folder, trash,
                 allow_duplicates, location, time, dest_path, media,
                 prepared):
    FILESYSTEM.skipped_as_duplicate = False
    FILESYSTEM.imported_sidecars = []

    destination = _decode(destination)

    if not os.path.exists(_file):
        log.warn('Could not find %s' % _file)
        log.all('{"source":"%s", "error_msg":"Could not find %s"}' %
                  (_file, _file))
        return
    # A file in the library, i.e. when the source contains the destination,
    #  is not imported into it again.
    elif is_in_directory(_file, destination):
        log.all('{"source": "%s", "destination": "%s", "error_msg": "Source cannot be in destination"}' % (
            _file, destination))
        return

    if (prepared is not None and media in (None, prepared.media) and
            prepared.is_current()):
        media = prepared.media
        log.replay(prepared.messages)
    else:
        if prepared is not None and media is prepared.media:
            # The file changed since it was read
            media = None
        prepared = None
        media = prepare_media(
            _file, album_from_folder, location, time, media)
        if media is None:
            return

    # The video of a Live Photo is imported with its photo, it is looked
    #  for before the photo can be moved to the trash. gh-474
    live_photo_video = video_media = None
    if dest_path is None:
        live_photo_video, video_media = FILESYSTEM.find_live_photo_video(
            _file, media, with_media=True)
        if live_photo_video is None:
            dest_path = get_live_photo_video_dest_path(_file)

    dest_path = FILESYSTEM.process_file(
        _file, destination, media, allowDuplicate=allow_duplicates,
        move=False, dest_path=dest_path, prepared=prepared,
        # The name of its photo can be taken by the video of an earlier edit
        find_free_path=dest_path is not None,
        live_photo_video=live_photo_video)
    if dest_path:
        log.all('%s -> %s' % (_file, dest_path))
    skipped_as_duplicate = FILESYSTEM.skipped_as_duplicate
    imported_sidecars = FILESYSTEM.imported_sidecars

    video = None
    if live_photo_video:
        video = import_live_photo_video(
            live_photo_video, _file, dest_path, skipped_as_duplicate,
            destination, album_from_folder, allow_duplicates, location, time,
            video_media)
        # The result is the one of the photo
        FILESYSTEM.skipped_as_duplicate = skipped_as_duplicate
        FILESYSTEM.imported_sidecars = imported_sidecars

    if trash:
        # The photo and the video of a Live Photo stay together: they are
        #  only moved to the trash when both are in the library.
        if video is not None and video[1] is False:
            log.warn('Not moving %s to trash, the video of the Live Photo '
                     'was not imported' % _file)
        else:
            move_to_trash(_file, dest_path, imported_sidecars)
            if video is not None:
                video_path, status, video_dest_path, sidecars = video
                move_to_trash(video_path, video_dest_path, sidecars)

    return dest_path or None


class DelayedTrash:
    """Moves the files of an import to the trash after their checksums are
    written to the disk, to use with ``with``.

    Otherwise a crash or a power cut leaves files which are not in the source
    anymore and which elodie does not know: they are imported again when they
    are given to it again, and programs which ask the hash db wait for them.
    Writing a large hash db takes a second, so it is done for the files of
    some seconds together.
    """
    #: Seconds between two writes
    interval = 30
    #: The one of the import which runs
    current = None

    def __init__(self):
        self.files = []
        self.last = clock.monotonic()
        self.has_errors = False

    def __enter__(self):
        DelayedTrash.current = self
        return self

    def __exit__(self, *_):
        # Also when the import is stopped, i.e. with Ctrl-C
        DelayedTrash.current = None
        self.empty()

    def empty_when_due(self):
        if clock.monotonic() - self.last >= self.interval:
            self.empty()

    def empty(self):
        files, self.files = self.files, []
        if files and not Db.flush_shared():
            log.error('Not moving %d files to the trash, their checksums '
                      'could not be written' % len(files))
            self.has_errors = True
        else:
            for arguments in files:
                try:
                    move_to_trash_now(*arguments)
                except Exception as e:
                    report_exception(arguments[0], e)
                    self.has_errors = True
        self.last = clock.monotonic()


def move_to_trash(_file, dest_path, imported_sidecars):
    """Move an imported file and its sidecars to the trash, during an import
    after their checksums are written. See move_to_trash_now().
    """
    if DelayedTrash.current is not None and not constants.dry_run:
        DelayedTrash.current.files.append(
            (_file, dest_path, imported_sidecars))
    else:
        move_to_trash_now(_file, dest_path, imported_sidecars)


def move_to_trash_now(_file, dest_path, imported_sidecars):
    """Move an imported file and the sidecars which were imported with it
    to the trash.

    :param str dest_path: Path of the file in the library, None if it was
        imported before (a duplicate).
    :param list imported_sidecars: Paths of its sidecar files.
    """
    # Only trash the source if it is safely in the destination: it was
    #  imported now or it had been imported before (a duplicate).
    if not dest_path and not is_imported(_file):
        log.warn('Not moving %s to trash, it was not imported' % _file)
    else:
        send_to_trash(_file)

    # Sidecars which were imported with the file follow it to the trash
    #  unless another file still uses them (i.e. IMG_1234.JPG and
    #  IMG_1234.CR3 use IMG_1234.xmp). gh-341
    for sidecar in imported_sidecars:
        if (not os.path.exists(sidecar) or
                FILESYSTEM.is_sidecar_shared(sidecar, _file)):
            continue
        send_to_trash(sidecar)


def send_to_trash(path):
    """Move a file to the trash with the AppleDouble file which macOS wrote
    next to it on a USB drive or network share, ._IMG_1234.MOV for
    IMG_1234.MOV. It only contains metadata of the file, it stayed behind.
    """
    directory, name = os.path.split(path)
    apple_double = os.path.join(directory, '._' + name)
    trashed_files = [path]
    if is_apple_double(apple_double):
        trashed_files.append(apple_double)
    for trashed in trashed_files:
        if constants.dry_run:
            print(f"[DRY-RUN] Would move to trash: {trashed}")
        else:
            modified = FILESYSTEM.get_directory_modified(trashed)
            send2trash(trashed)
            FILESYSTEM.update_directory_listing(trashed, False, modified)


def import_live_photo_video(video, photo, photo_dest_path,
                            photo_skipped_as_duplicate, destination,
                            album_from_folder, allow_duplicates, location,
                            time, video_media=None):
    """Import the video of a Live Photo next to its photo with the same
    name, whatever its own date and location say. gh-474

    Its result is recorded with record_live_photo_video() so the command
    reports it once.

    :returns: tuple of the video, its status (True, None for a duplicate,
        False for an error), its path in the library and its imported
        sidecars. None if it was handled already, i.e. with a copy of the
        photo which has the same identifier.
    """
    if os.path.abspath(video) in FILESYSTEM.live_photo_videos:
        return None

    # The photo may have been imported before, the video goes next to it
    if not photo_dest_path and photo_skipped_as_duplicate:
        photo_dest_path = get_imported_path(photo)

    video_dest_path = None
    sidecars = []
    if not photo_dest_path:
        # It stays with its photo in the source so they are imported
        #  together once the photo can be imported.
        log.error('Could not import %s since its photo %s was not '
                  'imported' % (video, photo))
        status = False
    else:
        try:
            video_dest_path = import_file(
                video, destination, album_from_folder, False,
                allow_duplicates, location, time,
                dest_path=FILESYSTEM.get_live_photo_video_path(
                    photo_dest_path, video),
                media=video_media)
            sidecars = FILESYSTEM.imported_sidecars
            if video_dest_path:
                status = True
            elif FILESYSTEM.skipped_as_duplicate:
                status = None
            else:
                status = False
        except Exception as e:
            report_exception(video, e)
            status = False
    record_live_photo_video(video, status)
    return (video, status, video_dest_path, sidecars)


def get_live_photo_video_dest_path(video):
    """The path in the library of the video of a Live Photo which is
    imported on its own, i.e. when only the video is given or the photos
    were imported before without the videos: next to its photo if the photo
    was imported before. gh-474

    :returns: str or None, i.e. when it is not the video of a Live Photo or
        its photo was not imported
    """
    photo = FILESYSTEM.find_live_photo_photo(video)
    if photo is None:
        return None
    photo_dest_path = get_imported_path(photo)
    if photo_dest_path is None:
        return None
    return FILESYSTEM.get_live_photo_video_path(photo_dest_path, video)


def record_live_photo_video(video, status):
    """Record the result of a video which was handled with its photo, the
    command reports it and skips it when it comes to it.
    """
    FILESYSTEM.live_photo_videos[os.path.abspath(video)] = status
    FILESYSTEM.new_live_photo_videos.append((video, status))


def reset_live_photo_videos():
    FILESYSTEM.live_photo_videos = {}
    FILESYSTEM.new_live_photo_videos = []


def get_imported_path(_file):
    """Get the path of an identical copy of _file which was imported before.

    :returns: str or None
    """
    # The shared Db knows the files imported earlier in this run
    db = Db.shared()
    checksum_file = db.get_hash(db.checksum(_file))
    if (checksum_file is not None and os.path.isfile(checksum_file) and
            os.path.abspath(checksum_file) != os.path.abspath(_file)):
        return checksum_file
    return None


def sort_photos_first(files):
    """Sort files with the videos last, so the video of a Live Photo is
    handled with its photo. gh-474
    Edited pictures go first, so their originals are still there. See
    take_metadata_of_original().
    """
    video_extensions = FILESYSTEM.live_photo_video_extensions
    return sorted(
        files,
        key=lambda f: (os.path.splitext(f)[1][1:].lower() in video_extensions,
                       EDITED_PICTURE.match(os.path.basename(f)) is None,
                       f)
    )


def is_in_directory(path, directory):
    """Check if path is inside directory, in any of its subfolders.
    """
    path = os.path.realpath(path)
    directory = os.path.realpath(directory)
    try:
        return (path != directory and
                os.path.commonpath([path, directory]) == directory)
    except ValueError:
        # On different drives on Windows
        return False


def not_in_directory(files, directory):
    """The files which are not inside directory, like is_in_directory() but
    the folder of the files is only looked up once.

    :returns: generator
    """
    inside = {}
    for path in files:
        if os.path.islink(path):
            # It can be anywhere else
            if not is_in_directory(path, directory):
                yield path
            continue
        folder = os.path.dirname(path)
        if folder not in inside:
            inside[folder] = is_in_directory(path, directory)
        if not inside[folder]:
            yield path


def report_exception(_file, exception):
    """Report an unexpected error for one file so the others can still
    be processed. The traceback is shown with --debug.
    """
    log.error('Could not process %s: %s: %s' % (
        _file, type(exception).__name__, exception))
    log.info(traceback.format_exc())


def parse_time(time_string):
    """Parse the value of --time.

    :returns: datetime or None if it is not in a supported format
    """
    for time_format in TIME_FORMATS:
        try:
            return datetime.strptime(time_string, time_format)
        except ValueError:
            pass
    return None


def validate_time(context, parameter, value):
    if value is not None and parse_time(value) is None:
        raise click.BadParameter(
            'Use YYYY-mm-dd hh:ii:ss or YYYY-mm-dd, not %s' % value)
    return value


def check_location(location_name):
    """Exit before any file is changed if the location of --location
    cannot be found, it would fail for every file.
    """
    if location_name and get_coordinates(location_name) is None:
        log.error('Could not find the location %s' % location_name)
        sys.exit(1)


def get_coordinates(location_name):
    """Coordinates of a place.

    :returns: tuple(float) or None if it could not be found
    """
    coordinates = geolocation.coordinates_by_name(location_name)
    if (not coordinates or coordinates.get('latitude') is None or
            coordinates.get('longitude') is None):
        return None
    return (coordinates['latitude'], coordinates['longitude'])


def is_imported(_file):
    """Check if an identical copy of _file exists at another path, i.e.
    it was imported before.
    """
    return get_imported_path(_file) is not None

@click.command('batch')
@click.option('--debug', default=False, is_flag=True,
              help='Show more verbose debug output.')
@click.option('--dry-run', default=False, is_flag=True,
              help='Show what would be done without making any changes.')
@with_database_lock
def _batch(debug, dry_run):
    """Run batch() for all plugins.
    """
    constants.debug = debug
    constants.dry_run = dry_run
    plugins = Plugins()
    if not plugins.run_batch():
        sys.exit(1)


@click.command('import')
@click.option('--destination', type=click.Path(file_okay=False),
              required=True, help='Copy imported files into this directory.')
@click.option('--source', type=click.Path(file_okay=False),
              help='Import files from this directory, if specified.')
@click.option('--file', type=click.Path(dir_okay=False),
              help='Import this file, if specified.')
@click.option('--album-from-folder', default=False, is_flag=True,
              help="Use images' folders as their album names.")
@click.option('--trash', default=False, is_flag=True,
              help='After copying files, move the old files to the trash.')
@click.option('--allow-duplicates', default=False, is_flag=True,
              help='Import the file even if it\'s already been imported.')
@click.option('--location', help=('Update the image location. Location '
                                  'should be the name of a place, like "Las '
                                  'Vegas, NV".'))
@click.option('--time', callback=validate_time,
              help=('Update the image time. Time should be in '
                    'YYYY-mm-dd hh:ii:ss or YYYY-mm-dd format.'))
@click.option('--debug', default=False, is_flag=True,
              help='Show more verbose debug output.')
@click.option('--dry-run', default=False, is_flag=True,
              help='Show what would be done without making any changes.')
@click.option('--exclude-regex', default=set(), multiple=True,
              help='Regular expression for directories or files to exclude.')
@click.option('--report', type=click.Path(dir_okay=False),
              help='Write the paths of the files imported now (not duplicates) to this file, one per line.')
@workers_option
@click.argument('paths', nargs=-1, type=click.Path())
@with_database_lock
def _import(destination, source, file, album_from_folder, trash, allow_duplicates, location, time, debug, dry_run, exclude_regex, report, paths):
    """Import files or directories by reading their EXIF and organizing them accordingly.
    """
    constants.debug = debug
    constants.dry_run = dry_run
    has_errors = False
    result = Result()

    destination = _decode(destination)
    destination = os.path.abspath(os.path.expanduser(destination))

    files = set()
    paths = set(paths)
    if source:
        source = _decode(source)
        paths.add(source)
    if file:
        paths.add(file)

    # if no exclude list was passed in we check if there's a config
    if len(exclude_regex) == 0:
        config = load_config()
        if 'Exclusions' in config:
            exclude_regex = [value for key, value in config.items('Exclusions')]

    exclude_regex_list = set(exclude_regex)

    for path in paths:
        path = os.path.expanduser(path)
        if os.path.isdir(path):
            # Files which are in the library already, i.e. when the source
            #  contains the destination, are skipped.
            files.update(not_in_directory(
                FILESYSTEM.get_all_files(path, None, exclude_regex_list),
                destination))
        else:
            if not FILESYSTEM.should_exclude(path, exclude_regex_list, True):
                files.add(path)

    if files:
        check_location(location)

    # Photos go first so the video of a Live Photo is imported with its
    #  photo. gh-474
    imported = []
    reset_live_photo_videos()
    files = sort_photos_first(files)
    with DelayedTrash() as delayed_trash, Prefetcher(
            files,
            lambda path: prepare_media(
                path, album_from_folder, location, time),
            FILESYSTEM, destination, allow_duplicates,
            # Also a few files: when the import is killed, the next one knows
            #  the prepared copies and does not import the files twice
            minimum_files=1 if trash else None) as prefetcher:
        for position, current_file in enumerate(files):
            if os.path.abspath(current_file) in FILESYSTEM.live_photo_videos:
                # Imported with its photo, reported then
                continue
            prefetcher.advance(position)
            try:
                dest_path = import_file(current_file, destination,
                                        album_from_folder, trash,
                                        allow_duplicates, location, time)
            except Exception as e:
                report_exception(current_file, e)
                dest_path = None
                FILESYSTEM.skipped_as_duplicate = False
            prefetcher.finish(current_file)
            if dest_path:
                status = True
                imported.append(dest_path)
            elif FILESYSTEM.skipped_as_duplicate:
                status = None  # duplicate, it is in the library already
            else:
                status = False  # error
            result.append((current_file, status))
            has_errors = has_errors or status is False
            has_errors = report_live_photo_videos(result) or has_errors
            delayed_trash.empty_when_due()
    has_errors = has_errors or delayed_trash.has_errors

    if report and not dry_run:
        with open(report, 'w', encoding='utf-8',
                  errors='surrogateescape') as handle:
            for path in imported:
                handle.write(path + '\n')

    # The databases are written periodically, the rest before the summary
    if not Db.flush_shared():
        has_errors = True
    result.write()

    if has_errors:
        sys.exit(1)


def keep_checksums(hash_db, previous, know_original):
    """Add the checksums of the previous database to the ones of the files:
    those of the originals the files were imported from and which are not in
    the files, i.e. of imports by an older version. gh-311

    Only for files with a content the previous database knows. They can have
    another path now.

    :param dict hash_db: Paths by the checksums of the content of the files.
    :param previous: tuples of checksum and path
    :param set know_original: Paths of the files which contain the checksum
        of their original. Older checksums of the path can be the ones of
        another file which was there.
    """
    by_path = {}
    for checksum, path in previous:
        by_path.setdefault(os.path.abspath(path), []).append(checksum)
    known = {}
    for path, checksums in by_path.items():
        # The one of the content was added last
        found = [hash_db[c] for c in reversed(checksums) if c in hash_db]
        if found:
            current = path if path in found else found[0]
            if current not in know_original:
                known.update((checksum, current) for checksum in checksums)
    for checksum, path in known.items():
        hash_db.setdefault(checksum, path)


def get_original_checksums(paths):
    """Read the checksums of the originals from imported files. gh-311

    :returns: generator of tuples of checksum and path
    """
    # Undecodable names are read alone: they change how all names in the
    #  output of ExifTool are decoded
    batches, batch = [], []
    for path in paths:
        if has_line_break(path):
            continue
        try:
            path.encode('utf-8')
        except UnicodeEncodeError:
            batches.append([path])
            continue
        batch.append(path)
        if len(batch) == 50:
            batches.append(batch)
            batch = []
    if batch:
        batches.append(batch)

    def read(batch):
        try:
            return ExifTool().execute_json(
                '-' + Media.original_checksum_key,
                *[file_argument(path) for path in batch])
        except ValueError:
            # No output, i.e. for a file which is gone
            return []

    # Each thread has its own ExifTool. They are started here: on Linux it
    #  exits with the thread which started it.
    exiftools = []
    if len(batches) > 1 and workers.count() > 1:
        exiftools = [ExifTool().another() for _ in range(workers.count())]
    waiting = list(exiftools)
    try:
        for exiftool in exiftools:
            exiftool.start()
        results = (workers.ordered_map(
            read, batches, initializer=lambda: waiting.pop().use_in_thread())
            if exiftools else ((batch, read(batch), None) for batch in batches))
        yield from _get_checksums_of_output(results)
    finally:
        for exiftool in exiftools:
            exiftool.terminate()


def _get_checksums_of_output(results):
    for batch, output, error in results:
        if error is not None:
            raise error
        by_name = {os.path.normpath(path): path for path in batch}
        for attributes in output:
            checksum = str(attributes.get(Media.original_checksum_key))
            path = (batch[0] if len(batch) == 1 else
                    by_name.get(os.path.normpath(attributes['SourceFile'])))
            if path and re.match('[0-9a-f]{64}$', checksum):
                yield checksum, path


@click.command('generate-db')
@click.option('--source', type=click.Path(file_okay=False),
              required=True, help='Source of your photo library.')
@click.option('--debug', default=False, is_flag=True,
              help='Show more verbose debug output.')
@workers_option
@with_database_lock
def _generate_db(source, debug):
    """Regenerate the hash.json database which contains all of the sha256 signatures of media files. The hash.json file is located at ~/.elodie/.
    """
    constants.debug = debug
    result = Result()
    source = os.path.abspath(os.path.expanduser(source))

    if not os.path.isdir(source):
        log.error('Source is not a valid directory %s' % source)
        sys.exit(1)

    db = Db.shared()
    db.backup_hash_db()

    # It replaces the hash db when all files were read, an interrupted run
    #  keeps the previous one
    hash_db = {}
    unreadable = []
    for current_file, checksum, error in db.checksums(
            FILESYSTEM.get_all_files(source)):
        result.append((current_file, error is None))
        if error is not None:
            log.error('Could not read %s: %s' % (current_file, error))
            unreadable.append(current_file)
            continue
        hash_db[checksum] = current_file
        log.progress()

    if unreadable:
        # Keep what is known about them, they would be imported again
        paths = _checksums_by_path(db)
        for path in unreadable:
            for checksum in paths.get(os.path.abspath(path), ()):
                hash_db.setdefault(checksum, path)

    originals = list(get_original_checksums(list(hash_db.values())))
    keep_checksums(hash_db, db.all(), {path for checksum, path in originals})
    for checksum, path in originals:
        # A file with this content is the better one
        hash_db.setdefault(checksum, path)

    db.replace_hash_db(hash_db)
    db.update_hash_db()
    log.progress('', True)
    result.write()

    if unreadable:
        sys.exit(1)

@click.command('verify')
@click.option('--debug', default=False, is_flag=True,
              help='Show more verbose debug output.')
@workers_option
def _verify(debug):
    """Verify that the files in the library were not changed or damaged
    since they were imported (bit rot).
    """
    constants.debug = debug
    result = Result()
    db = Db.shared()
    # A file can have more than one checksum: the one of the source it was
    #  imported from (to find duplicates) and the one of its content after
    #  its metadata was written.
    checksums = {}
    for checksum, file_path in db.all():
        checksums.setdefault(file_path, set()).add(checksum)

    # A file which is missing or cannot be read has an error as well
    for file_path, actual_checksum, error in db.checksums(checksums):
        if error is not None and os.path.exists(file_path):
            log.error('Could not read %s: %s' % (file_path, error))
        if actual_checksum in checksums[file_path]:
            result.append((file_path, True))
            log.progress()
        else:
            result.append((file_path, False))
            log.progress('x')

    log.progress('', True)
    result.write()

    if result.error > 0:
        sys.exit(1)


def update_location(media, file_path, location_name):
    """Update location exif metadata of media.

    :returns: bool
    """
    coordinates = get_coordinates(location_name)
    if coordinates is None:
        log.error('Could not find the location %s' % location_name)
        return False

    if not media.set_location(*coordinates):
        log.error('Failed to update location of %s' % file_path)
        log.all('{"source":"%s", "error_msg":"Failed to update location"}' %
                file_path)
        return False
    return True


def update_time(media, file_path, time_string):
    """Update time exif metadata of media.

    :returns: bool
    """
    time = parse_time(time_string)
    if time is None:
        msg = ('Invalid time format. Use YYYY-mm-dd hh:ii:ss or YYYY-mm-dd')
        log.error(msg)
        log.all('{"source":"%s", "error_msg":"%s"}' % (file_path, msg))
        return False

    if not media.set_date_taken(time):
        log.error('Failed to update time of %s' % file_path)
        return False
    return True


def get_library_directory(media, file_path):
    """Get the folder of the library which contains a file, the one it
    was imported into.

    The folders of the file's current metadata are removed from its path.
    If the file is not in them (i.e. the configuration changed since the
    import) as many folders as the folder path definition has are removed.

    :returns: str
    """
    directory = os.path.dirname(os.path.abspath(file_path))
    parts = directory.split(os.sep)
    folder = FILESYSTEM.get_folder_path(media.get_metadata())
    if not folder:
        return directory

    folders = os.path.normpath(folder).split(os.sep)
    if (len(folders) < len(parts) and
            [os.path.normcase(f) for f in parts[-len(folders):]] ==
            [os.path.normcase(f) for f in folders]):
        return os.sep.join(parts[:-len(folders)]) or os.sep

    # '/path/to/file/photo.jpg' -> '/path/to/file' ->
    #  ['path','to','file'] -> ['path','to'] -> '/path/to'
    depth = len(FILESYSTEM.get_folder_path_definition())
    if depth == 0 or depth >= len(parts):
        return directory
    return os.sep.join(parts[:-depth]) or os.sep


def update_file(current_file, album, location, time, title, dest_path=None,
                media=None):
    """Update the metadata of a file and move it to its folder in the
    library.

    :param str dest_path: Move the file to this path instead of the one from
        its metadata, i.e. the video of a Live Photo next to its photo.
    :param media: Media object of the file which read its metadata already,
        i.e. the video of a Live Photo.
    :returns: bool
    """
    if not os.path.exists(current_file):
        log.warn('Could not find %s' % current_file)
        log.all('{"source":"%s", "error_msg":"Could not find %s"}' %
                  (current_file, current_file))
        return False

    if media is None:
        media = Media.get_class_by_file(current_file, get_all_subclasses())
    if not media:
        log.warn('Not a supported file (%s)' % current_file)
        log.all('{"source":"%s", "error_msg":"Not a supported file"}' %
                current_file)
        return False
    if not can_be_given_to_exiftool(media, current_file):
        return False

    live_photo_video = video_media = None
    if dest_path is None:
        # The library is found from the folders of the metadata before the
        #  update.
        destination = get_library_directory(media, current_file)
        # The video of a Live Photo follows its photo with the same
        #  changes, it is looked for before the photo is moved. gh-474
        live_photo_video, video_media = FILESYSTEM.find_live_photo_video(
            current_file, media, with_media=True)
    else:
        destination = os.path.dirname(dest_path)

    new_path = update_media(media, current_file, destination, album,
                            location, time, title, dest_path)

    if live_photo_video:
        update_live_photo_video(live_photo_video, current_file, new_path,
                                album, location, time, title, video_media)
    return bool(new_path)


def update_media(media, current_file, destination, album, location, time,
                 title, dest_path=None):
    """Update the metadata of a file and move it.

    :returns: str its new path or None
    """
    if location and not update_location(media, current_file, location):
        return None
    if time and not update_time(media, current_file, time):
        return None
    # An empty album or title is removed
    if album is not None and not media.set_album(album):
        log.error('Failed to update album of %s' % current_file)
        return None

    # Updating a title can be problematic when doing it 2+ times on a file.
    # You would end up with img_001.jpg -> img_001-first-title.jpg ->
    # img_001-first-title-second-title.jpg.
    # To resolve that we have to track the prior title (if there was one.
    # Then we massage the updated_media's metadata['base_name'] to remove
    # the old title.
    # Since FileSystem.get_file_name() relies on base_name it will properly
    #  rename the file by updating the title instead of appending it.
    remove_old_title_from_name = False
    if title is not None:
        # We call get_metadata() to cache it before making any changes
        metadata = media.get_metadata()
        original_title = metadata['title']
        if not media.set_title(title):
            log.error('Failed to update title of %s' % current_file)
            return None
        if original_title:
            # As FileSystem.get_file_name() wrote it into the name
            original_title = FILESYSTEM.capitalize_name(
                FILESYSTEM.name_part(original_title))
            original_base_name = metadata['base_name']
            remove_old_title_from_name = True

    if constants.dry_run:
        # Nothing was written to the file so we use the metadata
        #  which was updated in memory.
        updated_media = media
    else:
        updated_media = Media.get_class_by_file(current_file,
                                                get_all_subclasses())
    # See comments above on why we have to do this when titles
    # get updated.
    if remove_old_title_from_name and len(original_title) > 0:
        updated_media.get_metadata()
        updated_media.set_metadata_basename(
            original_base_name.replace('-%s' % original_title, ''))

    dest_path = FILESYSTEM.process_file(current_file, destination,
        updated_media, move=True, allowDuplicate=True, dest_path=dest_path)
    log.info('%s -> %s' % (current_file, dest_path))
    log.all('{"source":"%s", "destination":"%s"}' % (current_file,
                                                       dest_path))
    # If the folder we moved the file out of or its parent are empty
    # we delete it.
    FILESYSTEM.delete_directory_if_empty(os.path.dirname(current_file))
    FILESYSTEM.delete_directory_if_empty(
        os.path.dirname(os.path.dirname(current_file)))
    return dest_path or None




def update_live_photo_video(video, photo, photo_dest_path, album, location,
                            time, title, video_media=None):
    """Update the video of a Live Photo like its photo and move it next to
    it. gh-474
    """
    if os.path.abspath(video) in FILESYSTEM.live_photo_videos:
        return
    if not photo_dest_path:
        # It stays with its photo
        log.error('Could not update %s since its photo %s was not '
                  'updated' % (video, photo))
        status = False
    else:
        try:
            status = update_file(
                video, album, location, time, title,
                dest_path=FILESYSTEM.get_live_photo_video_path(
                    photo_dest_path, video),
                media=video_media)
        except Exception as e:
            report_exception(video, e)
            status = False
    record_live_photo_video(video, status)


def report_live_photo_videos(result):
    """Add the results of the videos of Live Photos which were handled with
    their photo.

    :returns: bool whether one failed
    """
    failed = False
    for video, status in FILESYSTEM.new_live_photo_videos:
        result.append((video, status))
        failed = failed or status is False
    FILESYSTEM.new_live_photo_videos = []
    return failed


@click.command('update')
@click.option('--album', help='Update the image album.')
@click.option('--location', help=('Update the image location. Location '
                                  'should be the name of a place, like "Las '
                                  'Vegas, NV".'))
@click.option('--time', callback=validate_time,
              help=('Update the image time. Time should be in '
                    'YYYY-mm-dd hh:ii:ss or YYYY-mm-dd format.'))
@click.option('--title', help='Update the image title.')
@click.option('--remove', multiple=True,
              type=click.Choice(['album', 'title']),
              help='Remove the album or the title, can be used twice.')
@click.option('--debug', default=False, is_flag=True,
              help='Show more verbose debug output.')
@click.option('--dry-run', default=False, is_flag=True,
              help='Show what would be done without making any changes.')
@click.argument('paths', nargs=-1,
                required=True)
@with_database_lock
def _update(album, location, time, title, remove, paths, debug, dry_run):
    """Update a file's EXIF. Automatically modifies the file's location and file name accordingly.
    """
    constants.debug = debug
    constants.dry_run = dry_run
    if not (album or location or time or title or remove):
        raise click.UsageError(
            'Nothing to update, use --album, --location, --time, --title or '
            '--remove.')
    for name, value in (('album', album), ('title', title)):
        if value and name in remove:
            raise click.UsageError(
                'Use --%s or --remove %s, not both.' % (name, name))
    # An empty --album does not remove it: it can be a mistake, i.e. a
    #  variable of a script which is not set. gh-142
    album = '' if 'album' in remove else album or None
    title = '' if 'title' in remove else title or None

    has_errors = False
    result = Result()

    files = set()
    for path in paths:
        path = os.path.expanduser(path)
        if os.path.isdir(path):
            files.update(FILESYSTEM.get_all_files(path, None))
        else:
            files.add(path)

    check_location(location)

    # Photos go first so the video of a Live Photo is updated with its
    #  photo. gh-474
    reset_live_photo_videos()
    for current_file in sort_photos_first(files):
        if os.path.abspath(current_file) in FILESYSTEM.live_photo_videos:
            # Updated with its photo, reported then
            continue
        try:
            # Given only the video of a Live Photo, its photo is updated and
            #  the video with it, so they stay together
            photo = FILESYSTEM.find_live_photo_photo(current_file)
            if photo is not None:
                current_file = photo
            status = update_file(current_file, album, location, time, title)
        except Exception as e:
            report_exception(current_file, e)
            status = False
        result.append((current_file, status))
        has_errors = has_errors or not status
        has_errors = report_live_photo_videos(result) or has_errors

    # The databases are written periodically, the rest before the summary
    if not Db.flush_shared():
        has_errors = True
    result.write()

    if has_errors:
        sys.exit(1)


@click.command('auto-albums')
@click.option('--apply', 'apply_changes', default=False, is_flag=True,
              help='Write the albums. Without it only the files which would get one are listed (a dry run).')
@click.option('--limit', type=int, default=0,
              help='Change at most this many files, 0 for all. The rest is for the next run.')
@click.option('--library', type=click.Path(file_okay=False), required=True,
              help='The library the files are in: they are organized in it as after an update.')
@click.option('--debug', default=False, is_flag=True,
              help='Show more verbose debug output.')
@click.argument('paths', nargs=-1, required=True)
@with_database_lock
def _auto_albums(apply_changes, limit, library, debug, paths):
    """Give the files of a library the albums of the [AutoAlbums] rules, once
    (files with the marker are skipped), and say which rule matched.
    """
    constants.debug = debug
    constants.dry_run = not apply_changes
    library = os.path.abspath(os.path.expanduser(_decode(library)))
    config = get_auto_albums_config()
    if config is None:
        raise click.UsageError('Set screenshots_album in the [AutoAlbums] section of config.ini.')

    files = set()
    for path in paths:
        path = os.path.expanduser(path)
        if os.path.isdir(path):
            files.update(FILESYSTEM.get_all_files(path, None))
        else:
            files.add(path)

    changed = 0
    counts = {}
    has_errors = False
    for current_file in sorted(files):
        if limit and changed >= limit:
            break
        try:
            media = Media.get_class_by_file(current_file, get_all_subclasses())
            if not media or not isinstance(media, Photo):
                continue
            attributes = media.get_exiftool_attributes() or {}
            rule = None if auto_albums.already_applied(attributes) else auto_albums.match(attributes, config, current_file)
            if rule is None:
                continue
            counts[rule] = counts.get(rule, 0) + 1
            changed += 1
            log.all('%s: %s' % (rule, current_file))
            if not apply_changes:
                continue
            if not is_in_directory(current_file, library):
                log.error('%s is not in the library %s' % (current_file, library))
                has_errors = True
                continue
            if apply_auto_albums(media, current_file, config) is None:
                has_errors = True
                continue
            # The hash of the file changed with its metadata: the database is updated as when the file is moved
            updated = Media.get_class_by_file(current_file, get_all_subclasses())
            FILESYSTEM.process_file(current_file, library, updated, move=True, allowDuplicate=True)
        except Exception as e:
            report_exception(current_file, e)
            has_errors = True

    if not Db.flush_shared():
        has_errors = True
    log.all('%s %d files%s' % ('Changed' if apply_changes else 'Would change', changed,
                               (' (' + ', '.join('%s %d' % kv for kv in sorted(counts.items())) + ')') if counts else ''))
    if has_errors:
        sys.exit(1)


def _folder_albums_errors(command):
    """Report what the user has to correct without a traceback."""
    @functools.wraps(command)
    def reported(*args, **kwargs):
        try:
            return command(*args, **kwargs)
        except folder_albums.FolderAlbumsError as e:
            raise click.ClickException(str(e)) from e
    return reported


@click.group('folder-albums')
def _folder_albums():
    """Give files which were imported before the albums of the folders they came from, see docs/folder-albums.md.
    """


@_folder_albums.command('scan')
@click.option('--inventory', type=click.Path(dir_okay=False), required=True,
              help='Write what was found to this file. Files which are in it already are not read again.')
@click.option('--known', type=click.Path(exists=True, dir_okay=False), multiple=True,
              help='Another inventory, i.e. of the log of an import: its files with a checksum are not read.')
@click.argument('source', type=click.Path(exists=True, file_okay=False))
@_folder_albums_errors
def _folder_albums_scan(inventory, known, source):
    """Record the folder and the checksum of each original in SOURCE. The originals are only read.
    """
    source = os.path.abspath(os.path.expanduser(source))
    present = [path for path in (inventory,) + known if os.path.exists(path)]
    done = {key for key, checksums in
            folder_albums.merge_inventories(present).items() if checksums}
    db = Db.shared()
    found = skipped = errors = 0
    with open(inventory, 'a', encoding='utf-8') as handle:
        def key_of(path):
            folder, name = os.path.split(os.path.relpath(path, source))
            return folder.replace(os.sep, '/'), name

        paths = []
        for path in sorted(FILESYSTEM.get_all_files(source, None)):
            if key_of(path) in done:
                skipped += 1
            else:
                paths.append(path)
        for path, checksum, error in db.checksums(paths):
            folder, name = key_of(path)
            if error is not None:
                log.error('Could not read %s: %s' % (path, error))
                errors += 1
                continue
            folder_albums.write_record(handle, folder, name, [checksum])
            handle.flush()
            found += 1
            if found % 1000 == 0:
                log.all('%d files read' % found)
    log.all('Read %d files, %d were known, %d errors' % (found, skipped, errors))
    if errors:
        sys.exit(1)


@_folder_albums.command('list')
@click.option('--inventory', type=click.Path(exists=True, dir_okay=False), multiple=True, required=True,
              help='An inventory, can be given more than once.')
@click.option('--albums', type=click.Path(exists=True, dir_okay=False),
              help='A text file with the albums there are already, one per line. The list says which ones are joined.')
@click.option('--previous', type=click.Path(exists=True, dir_okay=False),
              help='An edited list whose albums are kept.')
@click.option('--delimiter', type=click.Choice([',', ';']), default=',',
              help='Of the columns. Excel wants ; where the decimal separator is a comma.')
@click.argument('output', type=click.Path(dir_okay=False))
@click.option('--ignore', multiple=True, metavar='REGEX',
              help='A folder name which says nothing: the folder gets the album of its parent. Can be given more than once.')
@_folder_albums_errors
def _folder_albums_list(inventory, albums, previous, delimiter, ignore, output):
    """Write the list of folders with a suggested album for each to OUTPUT, to be edited. An existing file is not replaced.
    """
    if os.path.exists(output):
        raise click.ClickException('%s exists. Write to another file, with --previous to keep its albums.' % output)
    known = []
    if albums:
        with open(albums, encoding='utf-8') as handle:
            known = [line.strip() for line in handle if line.strip()]
    for pattern in ignore:
        try:
            re.compile(pattern)
        except re.error as e:
            raise click.BadParameter('%s: %s' % (pattern, e), param_hint='--ignore') from e
    rows = folder_albums.build_list(
        folder_albums.merge_inventories(inventory), known,
        folder_albums.read_list(previous) if previous else None, ignore)
    folder_albums.write_list(output, rows, delimiter)
    with_album = [row for row in rows if row['album']]
    log.all('%d folders, %d with an album (%d photos), %d without (%d photos)' % (
        len(rows), len(with_album), sum(row['photos'] for row in with_album),
        len(rows) - len(with_album), sum(row['photos'] for row in rows if not row['album'])))


def _checksums_by_path(db):
    paths = {}
    for checksum, path in db.all():
        paths.setdefault(os.path.abspath(path), set()).add(checksum)
    return paths


def _change_albums(path, change, checksums, db):
    """Write the albums of one file in place. Its name, folder and modification time stay: an album is no reason to move a file
    here, a library application takes a moved file for a new one.

    :param change: function from the current album value to the new one
    :param set checksums: of the file, the one of its new content is added
    :returns: str the new value
    """
    media = Media.get_class_by_file(path, get_all_subclasses())
    value = change(media.get_album())
    if media.set_album(value) is not True:
        raise RuntimeError('the album could not be written')
    written = Media.get_class_by_file(path, get_all_subclasses())
    if (written.get_album() or '') != value:
        raise RuntimeError('the album was not in the file after it was written')
    checksum = db.checksum(path)
    db.add_hash(checksum, path)
    checksums.add(checksum)
    db.update_hash_db(periodically=True)
    return value


def _is_album_media(media):
    return isinstance(media, (Photo, Video))


@_folder_albums.command('apply')
@click.option('--inventory', type=click.Path(exists=True, dir_okay=False), multiple=True, required=True,
              help='An inventory, can be given more than once.')
@click.option('--list', 'list_path', type=click.Path(exists=True, dir_okay=False), required=True,
              help='The edited list of folders and albums.')
@click.option('--journal', 'journal_path', type=click.Path(dir_okay=False), required=True,
              help='What is written to which file, for later runs and for undo. Keep it.')
@click.option('--library', type=click.Path(exists=True, file_okay=False), required=True,
              help='The library, a file outside of it is never changed.')
@click.option('--album', 'only', multiple=True, help='Only this album, can be given more than once.')
@click.option('--limit', type=int, default=0,
              help='Change at most this many photos (each with the video of its Live Photo), 0 for all. The rest is for the next run.')
@click.option('--apply', 'apply_changes', default=False, is_flag=True,
              help='Write the albums. Without it only what would change is listed (a dry run).')
@with_database_lock
@_folder_albums_errors
def _folder_albums_apply(inventory, list_path, journal_path, library, only, limit, apply_changes):
    """Add the albums of the list to the files of the library. The albums a file has stay.
    """
    library = os.path.abspath(os.path.expanduser(_decode(library)))
    db = Db.shared()
    wanted, unmatched, unlisted = folder_albums.plan(
        folder_albums.merge_inventories(inventory), folder_albums.read_list(list_path), db.hash_db)
    journal = folder_albums.Journal(journal_path)
    if only:
        only = {folder_albums.normalize_album(name) for name in only}
        unknown = only - set().union(*wanted.values()) if wanted else only
        if unknown:
            raise click.ClickException('No photo gets the album %s' % ', '.join(sorted(unknown)))
        wanted = {path: albums & only for path, albums in wanted.items() if albums & only}
    checksums_by_path = _checksums_by_path(db)

    counts = {'changed': 0, 'had': 0, 'handled': 0, 'gone': 0, 'unwritable': 0, 'errors': 0}
    # The video of a Live Photo has the albums of its photo, whichever of the two is in the inventory
    seen = set()
    per_album = {}
    stopped = False
    for path in sorted(wanted):
        path = os.path.abspath(path)
        if path in seen:
            continue
        if limit and counts['changed'] >= limit:
            stopped = True
            break
        try:
            if not is_in_directory(path, library):
                log.error('%s is not in the library %s' % (path, library))
                counts['errors'] += 1
                continue
            if not os.path.isfile(path):
                # Taken out of the library since, i.e. deleted
                log.all('Gone: %s' % path)
                counts['gone'] += 1
                continue
            photo = FILESYSTEM.find_live_photo_photo(path)
            if photo is not None:
                path = os.path.abspath(photo)
                if path in seen:
                    continue
            media = Media.get_class_by_file(path, get_all_subclasses())
            files = [path]
            video = FILESYSTEM.find_live_photo_video(path, media)
            if video:
                files.append(os.path.abspath(video))
            seen.update(files)
            albums = set().union(*(wanted.get(f, set()) for f in files))

            pending = []
            for current in files:
                checksums = checksums_by_path.setdefault(current, set())
                left = albums - journal.handled_of(checksums)
                if left:
                    pending.append((current, checksums, left))
            if not pending:
                counts['handled'] += 1
                continue
            if not _is_album_media(media) or is_unwritable(path):
                log.all('Cannot store an album, add it by hand: %s: %s' % (path, '; '.join(sorted(albums))))
                counts['unwritable'] += 1
                continue

            changed = set()
            for current, checksums, left in pending:
                value = Media.get_class_by_file(current, get_all_subclasses()).get_album()
                missing = {name for name in left if auto_albums.merge_album(value, name) is not None}
                if missing and apply_changes:
                    journal.write('start', current, checksums, missing, before=value)
                    _change_albums(current, lambda v, names=missing: folder_albums.add_albums(v, names), checksums, db)
                if apply_changes:
                    # Also what the file had: taken out in Immich later, it stays out
                    journal.write('done', current, checksums, left)
                changed |= missing
            if not changed:
                counts['had'] += 1
                continue
            counts['changed'] += 1
            for name in changed:
                per_album[name] = per_album.get(name, 0) + 1
            log.all('%s: %s' % (path, '; '.join(sorted(changed))))
        except Exception as e:
            report_exception(path, e)
            counts['errors'] += 1

    if not Db.flush_shared():
        counts['errors'] += 1
    for folder, name in unmatched:
        log.all('Not in the library: %s/%s' % (folder, name))
    for folder in unlisted:
        log.all('Not in the list: %s' % folder)
    for name in sorted(per_album):
        log.all('%6d  %s' % (per_album[name], name))
    log.all('%s %d photos: %d had their albums, %d were done before, %d are gone, %d cannot store an album, '
            '%d originals are not in the library, %d errors%s' % (
                'Changed' if apply_changes else 'Would change', counts['changed'], counts['had'], counts['handled'],
                counts['gone'], counts['unwritable'], len(unmatched), counts['errors'],
                '. The limit was reached, the rest is for the next run' if stopped else ''))
    if counts['errors']:
        sys.exit(1)


@_folder_albums.command('undo')
@click.option('--journal', 'journal_path', type=click.Path(exists=True, dir_okay=False), required=True,
              help='The journal of the runs to undo.')
@click.option('--library', type=click.Path(exists=True, file_okay=False), required=True,
              help='The library, a file outside of it is never changed.')
@click.option('--album', 'only', multiple=True, help='Only this album, can be given more than once.')
@click.option('--apply', 'apply_changes', default=False, is_flag=True,
              help='Write the files. Without it only what would change is listed (a dry run).')
@with_database_lock
@_folder_albums_errors
def _folder_albums_undo(journal_path, library, only, apply_changes):
    """Take the albums which apply added out of the files again. Albums which a file had before or got since stay.
    """
    library = os.path.abspath(os.path.expanduser(_decode(library)))
    db = Db.shared()
    journal = folder_albums.Journal(journal_path)
    only = {folder_albums.normalize_album(name) for name in only}
    checksums_by_path = _checksums_by_path(db)
    paths = {os.path.abspath(db.hash_db[c]) for c, albums in journal.added.items() if albums and c in db.hash_db}
    changed = errors = 0
    for path in sorted(paths):
        try:
            checksums = checksums_by_path[path]
            albums = journal.added_of(checksums)
            albums = albums & only if only else albums
            if not albums or not os.path.isfile(path):
                continue
            if not is_in_directory(path, library):
                log.error('%s is not in the library %s' % (path, library))
                errors += 1
                continue
            value = Media.get_class_by_file(path, get_all_subclasses()).get_album() or ''
            present = {name for name in albums if auto_albums.merge_album(value, name) is None}
            if present:
                log.all('%s: %s' % (path, '; '.join(sorted(present))))
                changed += 1
                if apply_changes:
                    _change_albums(path, lambda v, names=present: folder_albums.remove_albums(v, names), checksums, db)
            if apply_changes:
                journal.write('undone', path, checksums, albums)
        except Exception as e:
            report_exception(path, e)
            errors += 1
    if not Db.flush_shared():
        errors += 1
    log.all('%s %d files, %d errors' % ('Changed' if apply_changes else 'Would change', changed, errors))
    if errors:
        sys.exit(1)


@click.command('repair')
@click.option('--library', type=click.Path(exists=True, file_okay=False), required=True,
              help='The library, a file outside of it is never changed.')
@click.option('--backup', type=click.Path(file_okay=False),
              help='Keep the damaged files in this directory, outside of the library. Needed with --apply.')
@click.option('--apply', 'apply_changes', default=False, is_flag=True,
              help='Repair the files. Without it only what would be repaired is listed (a dry run).')
@click.argument('paths', nargs=-1, required=True, type=click.Path(exists=True))
@with_database_lock
def _repair(library, backup, apply_changes, paths):
    """Repair files of the library which were imported before import did it, see docs/repair.md. Their names, folders and modification
    times stay.
    """
    library = os.path.abspath(os.path.expanduser(_decode(library)))
    if apply_changes and not backup:
        raise click.UsageError('--apply needs --backup')
    if backup:
        backup = os.path.abspath(os.path.expanduser(_decode(backup)))
        if backup == library or is_in_directory(backup, library):
            raise click.UsageError('--backup must be outside of the library')
    files = set()
    for path in paths:
        path = os.path.abspath(path)
        files.update(FILESYSTEM.get_all_files(path, None) if os.path.isdir(path) else [path])
    db = Db.shared()
    repaired = errors = 0
    for path in sorted(files):
        try:
            if not is_in_directory(path, library):
                log.error('%s is not in the library %s' % (path, library))
                errors += 1
                continue
            if is_unwritable(path):
                continue
            removed = repair(path, apply_changes=False)
            if removed is None:
                continue
            if apply_changes:
                checksum = db.checksum(path)
                os.makedirs(backup, mode=0o700, exist_ok=True)
                kept = os.path.join(backup, '%s-%s' % (checksum[:16], os.path.basename(path)))
                shutil.copy2(path, kept)
                if db.checksum(kept) != checksum:
                    raise RuntimeError('the backup %s differs from the file' % kept)
                if repair(path) is None:
                    raise RuntimeError('the file changed in the meantime')
                # The old checksum stays, the damaged file is still a duplicate
                db.add_hash(checksum, path)
                db.add_hash(db.checksum(path), path)
                db.update_hash_db(periodically=True)
            repaired += 1
            log.all('%s: %d stray bytes after its end: %s' % (path, len(removed), removed.hex()))
        except Exception as e:
            report_exception(path, e)
            errors += 1
    if not Db.flush_shared():
        errors += 1
    log.all('%s %d files, %d errors' % ('Repaired' if apply_changes else 'Would repair', repaired, errors))
    if errors:
        sys.exit(1)


def _terminate(signum, frame):
    raise KeyboardInterrupt


def stop_on_sigterm():
    """Stop on SIGTERM like on Ctrl-C, i.e. on docker stop. Without a
    handler it is ignored when elodie is the first process of a container
    which is killed after a timeout then.

    SIGHUP, i.e. when the terminal or SSH session of a long import is
    closed, stops it the same way, so the databases are written. Without a
    handler it killed elodie. With nohup it stays ignored.
    """
    for name in ('SIGTERM', 'SIGHUP'):
        signum = getattr(signal, name, None)
        if signum is not None and signal.getsignal(signum) != signal.SIG_IGN:
            signal.signal(signum, _terminate)


def print_all_names():
    """Print ? for a character the terminal cannot show or a name which is no
    valid text, i.e. from an old disk. An import stopped with an error."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')


@click.group()
def main():
    pass


main.add_command(_import)
main.add_command(_update)
main.add_command(_auto_albums)
main.add_command(_folder_albums)
main.add_command(_generate_db)
main.add_command(_verify)
main.add_command(_repair)
main.add_command(_batch)


if __name__ == '__main__':
    stop_on_sigterm()
    print_all_names()
    #Initialize ExifTool Subprocess
    exiftool_addedargs = [
       '-config',
        '"{}"'.format(constants.exiftool_config)
    ]
    with ExifTool(executable_=get_exiftool(), addedargs=exiftool_addedargs) as et:
        main()
