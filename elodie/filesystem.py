"""
General file system methods.

.. moduleauthor:: Jaisen Mathai <jaisen@jmathai.com>
"""

import filecmp
import os
import re
import time
from stat import S_IWUSR
from send2trash import send2trash

from elodie import compatability
from elodie import constants
from elodie import dates
from elodie import geolocation
from elodie import log
from elodie import repair
from elodie.config import load_config
from elodie.localstorage import Db
from elodie.media.base import Base, get_all_subclasses, is_apple_double
from elodie.media.media import Media
from elodie.media.photo import Photo
from elodie.media.video import Video
from elodie.plugins.plugins import Plugins

#: Most file systems allow 255 bytes for the name of a file or folder.
MAXIMUM_FOLDER_BYTES = 255
#: A temporary name is longer, .<name>.xxxxxxxx.elodie-tmp
MAXIMUM_NAME_BYTES = 234
#: Longer names are cut to this, which leaves room for -1 and .xmp
SHORTENED_BYTES = 225

#: They are allowed in names but break lists of files, terminals and the
#:  arguments of ExifTool.
CONTROL_CHARACTERS = re.compile('[\x00-\x1f\x7f]+')


def shorten(name, maximum):
    """Cut a name to a number of bytes, not within a character."""
    return os.fsencode(name)[:maximum].decode('utf-8', 'ignore').rstrip(' .-')


class FileSystem:
    """A class for interacting with the file system."""

    def __init__(self):
        # The default folder path is along the lines of 2017-06-17_01-04-14-dsc_1234-some-title.jpg
        self.default_file_name_definition = {
            'date': '%Y-%m-%d_%H-%M-%S',
            'name': '%date-%original_name-%title.%extension',
        }
        # The default folder path is along the lines of 2015-01-Jan/Chicago
        self.default_folder_path_definition = {
            'date': '%Y-%m-%b',
            'location': '%city',
            'full_path': '%date/%album|%location|"{}"'.format(
                            geolocation.__DEFAULT_LOCATION__
                         ),
        }
        self.cached_file_name_definition = None
        self.cached_folder_path_definition = None
        # Set by process_file() if the file was not imported because it was
        #  imported before, so it can be told apart from errors. gh-507
        self.skipped_as_duplicate = False
        # Sidecar files (i.e. edits in .xmp or .aae files) are imported with
        #  the file they belong to. gh-341
        self.default_sidecar_extensions = ('aae', 'xmp')
        # Set by process_file() to the sidecar files it imported
        self.imported_sidecars = []
        # Set by process_file() to the copy in the library of a file which
        #  was imported before
        self.duplicate_of = None
        # Folder listings to find sidecar files, see list_directory()
        self.directory_listings = {}

        # The video of an Apple Live Photo is stored next to the photo with
        #  the same name, i.e. IMG_1234.HEIC and IMG_1234.MOV. gh-474
        self.live_photo_video_extensions = ('mov', 'mp4')
        self.content_identifier_keys = (
            'MakerNotes:ContentIdentifier',  # photo
            'QuickTime:ContentIdentifier',  # video
        )
        # Results of the videos which were imported or updated with their
        #  photo by path, see elodie.py
        self.live_photo_videos = {}
        self.new_live_photo_videos = []
        # Python3 treats the regex \s differently than Python2.
        # It captures some additional characters like the unicode checkmark \u2713.
        # See build failures in Python3 here.
        #  https://travis-ci.org/jmathai/elodie/builds/483012902
        self.whitespace_regex = '[ \t\n\r\f\v]+'

        # Metadata, position and place name of a file, see get_place_name()
        self.last_place = None

        # The elodie.prefetch.Prefetcher of an import, which prepares files
        self.prefetcher = None

        # Instantiate a plugins object
        self.plugins = Plugins()

    def _file_operation(self, operation_type, src, dst=None):
        """Perform file operation with dry-run support."""
        if constants.dry_run:
            if dst:
                print(f"[DRY-RUN] Would {operation_type}: {src} -> {dst}")
            else:
                print(f"[DRY-RUN] Would {operation_type}: {src}")
            return True  # Simulate success

        # Perform actual operation. The cached listings of the directories
        #  are updated if nothing else changed them in the meantime.
        src_modified = self.get_directory_modified(src)
        if operation_type == 'move':
            dst_modified = self.get_directory_modified(dst)
            compatability._move(src, dst)
            self.update_directory_listing(src, False, src_modified)
            if os.path.dirname(src) == os.path.dirname(dst):
                # Renamed, the listing was updated for the removal
                dst_modified = self.get_directory_modified(dst)
            self.update_directory_listing(dst, True, dst_modified)
        elif operation_type == 'place':
            # A copy which was prepared, see elodie.prefetch
            dst_modified = self.get_directory_modified(dst)
            os.replace(src, dst)
            self.update_directory_listing(dst, True, dst_modified)
        elif operation_type == 'copy':
            dst_modified = self.get_directory_modified(dst)
            compatability._copyfile(src, dst)
            self.update_directory_listing(dst, True, dst_modified)
        elif operation_type == 'remove':
            os.remove(src)
            self.update_directory_listing(src, False, src_modified)
        elif operation_type == 'send2trash':
            send2trash(src)
            self.update_directory_listing(src, False, src_modified)
        return True

    def create_directory(self, directory_path):
        """Create a directory if it does not already exist.

        :param str directory_name: A fully qualified path of the
            to create.
        :returns: bool
        """
        try:
            if os.path.exists(directory_path):
                return True
            elif constants.dry_run:
                print(f"[DRY-RUN] Would create directory: {directory_path}")
                return True  # Simulate success
            else:
                os.makedirs(directory_path)
                return True
        except OSError:
            # OSError is thrown for cases like no permission
            pass

        return False

    def delete_directory_if_empty(self, directory_path):
        """Delete a directory only if it's empty.

        Instead of checking first using `len([name for name in
        os.listdir(directory_path)]) == 0`, we catch the OSError exception.

        :param str directory_name: A fully qualified path of the directory
            to delete.
        """
        try:
            os.rmdir(directory_path)
            return True
        except OSError:
            pass

        return False

    def get_all_files(self, path, extensions=None, exclude_regex_list=()):
        """Recursively get all files which match a path and extension.

        :param str path string: Path to start recursive file listing
        :param tuple(str) extensions: File extensions to include (whitelist)
        :returns: generator
        """
        # If extensions is None then we get all supported extensions
        if not extensions:
            extensions = set()
            subclasses = get_all_subclasses(Base)
            for cls in subclasses:
                extensions.update(cls.extensions)

        # Create a list of compiled regular expressions to match against the file path
        compiled_regex_list = [re.compile(regex) for regex in exclude_regex_list]
        for dirname, _dirnames, filenames in os.walk(path):
            for filename in filenames:
                # If file extension is in `extensions`
                # And if file path is not in exclude regexes
                # Then append to the list
                filename_path = os.path.join(dirname, filename)
                if (
                        os.path.splitext(filename)[1][1:].lower() in extensions and
                        not self.should_exclude(filename_path, compiled_regex_list, False) and
                        # Written by macOS next to files, ._IMG_1234.MOV
                        not is_apple_double(filename_path)
                    ):
                    yield filename_path

    def is_same_file(self, path, other_path):
        """Check if two paths are the same file, also if they are written
        differently: relative, through a symlink, as a hard link or with
        different case on a case-insensitive file system (Windows, macOS).

        :param str path: Path of a file.
        :param str other_path: Path of a file, which may not exist.
        :returns: bool
        """
        if os.path.exists(path) and os.path.exists(other_path):
            try:
                return os.path.samefile(path, other_path)
            except OSError:
                pass

        return (
            os.path.normcase(os.path.abspath(path)) ==
            os.path.normcase(os.path.abspath(other_path))
        )

    def get_current_directory(self):
        """Get the current working directory.

        :returns: str
        """
        return os.getcwd()

    def name_part(self, value):
        """A metadata value (title, album, ...) as get_file_name() puts it
        into a file name, before the capitalization of the whole name.
        """
        value = re.sub(self.whitespace_regex, '-', value.strip())
        # A / in a title must not make a folder
        return re.sub(r'[/\\]', '-', value)

    def capitalize_name(self, name):
        """A file name in the capitalization of [File] capitalization."""
        config = load_config()
        capitalization = (config['File'].get('capitalization')
                          if 'File' in config else None)
        if capitalization == 'upper':
            return name.upper()
        if capitalization == 'keep':
            return name
        return name.lower()

    def original_name_from_base_name(self, metadata):
        """The original name (without its extension) of a file that has
        none recorded, from its current name.

        We didn't always store original_name: a file an older Elodie
        processed carries the date prefix we used to add to the name, which
        is removed, so that re-running the program on it (and recording its
        original name when it is moved or copied) does not add the date
        again.

        :param dict metadata: The file's metadata (base_name).
        :returns: str
        """
        name = re.sub(
            r'^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-',
            '',
            metadata['base_name']
        )
        if(len(name) == 0):
            name = metadata['base_name']
        return name

    def recorded_original_name(self, metadata, _file):
        """The name set_original_name() records for a file that has none,
        the one get_file_name() builds its name from.

        :param dict metadata: The file's metadata (base_name).
        :param str _file: Path of the file, for its extension.
        :returns: str
        """
        return (self.original_name_from_base_name(metadata) +
                os.path.splitext(_file)[1])

    def format_date(self, mask, metadata):
        """The date taken in the format of strftime(). %f is the
        microsecond as in the documentation of Python, time.strftime() does
        not know it. gh-363"""
        mask = re.sub(
            '%(.)',
            # %% is matched as well, %%f is the text %f
            lambda match: ('%06d' % (metadata.get('microsecond') or 0)
                           if match.group(1) == 'f' else match.group(0)),
            mask)
        return time.strftime(mask, metadata['date_taken'])

    def get_file_name(self, metadata):
        """Generate file name for a photo or video using its metadata.

        Originally we hardcoded the file name to include an ISO date format.
        We use an ISO8601-like format for the file name prefix. Instead of
        colons as the separator for hours, minutes and seconds we use a hyphen.
        https://en.wikipedia.org/wiki/ISO_8601#General_principles

        PR #225 made the file name customizable and fixed issues #107 #110 #111.
        https://github.com/jmathai/elodie/pull/225

        :param media: A Photo or Video instance
        :type media: :class:`~elodie.media.photo.Photo` or
            :class:`~elodie.media.video.Video`
        :returns: str or None for non-photo or non-videos
        """
        if(metadata is None):
            return None

        # Get the name template and definition.
        # Name template is in the form %date-%original_name-%title.%extension
        # Definition is in the form
        #  [
        #    [('date', '%Y-%m-%d_%H-%M-%S')],
        #    [('original_name', '')], [('title', '')], // contains a fallback
        #    [('extension', '')]
        #  ]
        name_template, definition = self.get_file_name_definition()

        values = {}
        for parts in definition:
            this_value = None
            for this_part in parts:
                part, mask = this_part
                if part in ('date', 'day', 'month', 'year'):
                    this_value = self.format_date(mask, metadata)
                    break
                elif part in ('location', 'city', 'state', 'country'):
                    place_name = self.get_place_name(metadata)

                    location_parts = re.findall('(%[^%]+)', mask)
                    this_value = self.parse_mask_for_location(
                        mask,
                        location_parts,
                        place_name,
                    )
                    break
                elif part in ('album', 'extension', 'title'):
                    if metadata[part]:
                        this_value = self.name_part(metadata[part])
                        break
                elif part == 'original_name':
                    # First we check if we have metadata['original_name'].
                    # We have to do this for backwards compatibility because
                    #   we original did not store this back into EXIF.
                    if metadata[part]:
                        this_value = os.path.splitext(metadata['original_name'])[0]
                    else:
                        this_value = self.original_name_from_base_name(metadata)

                    # Lastly we want to sanitize the name
                    this_value = re.sub(self.whitespace_regex, '-', this_value.strip())
                elif part.startswith('"') and part.endswith('"'):
                    this_value = part[1:-1]
                    break

            # Values come from metadata, a / in a title must not make
            #  a folder.
            if this_value is not None:
                this_value = re.sub(r'[/\\]', '-', this_value)
            values[part] = this_value

        # A placeholder without a value is removed with the separator before
        #  it, i.e. -%title. This is done in the template: the end of a value,
        #  i.e. the ) of "photo (1)", is no separator.
        name = re.sub(
            '[^a-zA-Z0-9_%]*%([a-z_]+)',
            lambda match: ('' if values.get(match.group(1), '') is None
                           else match.group(0)),
            name_template)
        if name != name_template and name_template.startswith('%'):
            # The first placeholder was removed, i.e. of %title-%date
            name = re.sub('^[^a-zA-Z0-9_%.]+', '', name)
        # The values are inserted as they are and in one step, one can
        #  contain a placeholder
        name = re.sub(
            '%([a-z_]+)',
            lambda match: (match.group(0) if match.group(1) not in values
                           else values[match.group(1)]),
            name)

        name = self.limit_file_name(self.capitalize_name(
            CONTROL_CHARACTERS.sub('', name)))
        if name.strip() in ('', '.', '..'):
            # The path would be the one of a folder, i.e. for %original_name
            #  without %extension
            return '_'
        return name

    def limit_file_name(self, name):
        """Shorten a file name which is too long for the file system, i.e.
        with a long title. Its extension stays."""
        if len(os.fsencode(name)) <= MAXIMUM_NAME_BYTES:
            return name
        base, extension = os.path.splitext(name)
        if len(os.fsencode(extension)) > 20:
            # Text after a dot, [File] name can be without %extension
            base, extension = name, ''
        return shorten(
            base, SHORTENED_BYTES - len(os.fsencode(extension))) + extension

    def get_file_name_definition(self):
        """Returns a list of folder definitions.

        Each element in the list represents a folder.
        Fallback folders are supported and are nested lists.
        Return values take the following form.
        [
            ('date', '%Y-%m-%d'),
            [
                ('location', '%city'),
                ('album', ''),
                ('"Unknown Location", '')
            ]
        ]

        :returns: list
        """
        # If we've done this already then return it immediately without
        # incurring any extra work
        if self.cached_file_name_definition is not None:
            return self.cached_file_name_definition

        config = load_config()

        # If File is in the config we assume name and its
        #  corresponding values are also present
        config_file = self.default_file_name_definition
        if('File' in config):
            config_file = config['File']

        # Find all subpatterns of name that map to the components of the file's
        #  name.
        #  I.e. %date-%original_name-%title.%extension => ['date', 'original_name', 'title', 'extension']
        path_parts = re.findall(
                         r'(\%[a-z_]+)',
                         config_file['name']
                     )

        if not path_parts or len(path_parts) == 0:
            # A name without placeholders is used as it is
            self.cached_file_name_definition = (config_file['name'], [])
            return self.cached_file_name_definition

        self.cached_file_name_definition = []
        for part in path_parts:
            if part in config_file:
                part = part[1:]
                self.cached_file_name_definition.append(
                    [(part, config_file[part])]
                )
            else:
                this_part = []
                for p in part.split('|'):
                    p = p[1:]
                    this_part.append(
                        (p, config_file[p] if p in config_file else '')
                    )
                self.cached_file_name_definition.append(this_part)

        self.cached_file_name_definition = (config_file['name'], self.cached_file_name_definition)
        return self.cached_file_name_definition

    def get_folder_path_definition(self):
        """Returns a list of folder definitions.

        Each element in the list represents a folder.
        Fallback folders are supported and are nested lists.
        A folder which combines placeholders with each other or with other
        text (i.e. %year-%month) is kept as is and evaluated like %custom.
        Return values take the following form.
        [
            ('date', '%Y-%m-%d'),
            [
                ('location', '%city'),
                ('album', ''),
                ('"Unknown Location", '')
            ],
            [('%month, %location', '')]
        ]

        :returns: list
        """
        # If we've done this already then return it immediately without
        # incurring any extra work
        if self.cached_folder_path_definition is not None:
            return self.cached_folder_path_definition

        config = load_config()

        # If Directory is in the config we assume full_path and its
        #  corresponding values (date, location) are also present
        config_directory = self.default_folder_path_definition
        if('Directory' in config):
            config_directory = config['Directory']

        # Find all subpatterns of full_path that map to directories.
        #  I.e. %foo/%bar => ['foo', 'bar']
        #  I.e. %foo/%bar|%example|"something" => ['foo', 'bar|example|"something"']
        path_parts = re.findall(
                         r'(\%[^/]+)',
                         config_directory['full_path']
                     )

        if not path_parts or len(path_parts) == 0:
            # A path without placeholders is used as it is
            self.cached_folder_path_definition = [
                [('"{}"'.format(config_directory['full_path']), '')]]
            return self.cached_folder_path_definition

        self.cached_folder_path_definition = []
        for part in path_parts:
            this_part = []
            for p in part.split('|'):
                p = p.strip()
                # The % is optional for fallback strings (%"foo" or "foo").
                name = p[1:] if p.startswith('%') else p
                if '%' in name and not self.is_fallback_string(name):
                    # Placeholders combined with each other or other text,
                    #  i.e. %year-%month or %month, %location. gh-534
                    this_part.append((p, ''))
                else:
                    mask = ''
                    if name in config_directory:
                        mask = config_directory[name]
                    this_part.append((name, mask))
            self.cached_folder_path_definition.append(this_part)

        return self.cached_folder_path_definition

    def uses_locations(self):
        """Whether the names of places can be in the folders or file names."""
        config = load_config()
        folders = (config['Directory'] if 'Directory' in config
                   else self.default_folder_path_definition)
        names = (config['File'] if 'File' in config
                 else self.default_file_name_definition)
        used = ' '.join((folders.get('full_path', ''),
                         folders.get('custom', ''), names.get('name', '')))
        return re.search('%(location|city|state|country)', used) is not None

    def is_fallback_string(self, part):
        """Check if a part of a folder is a fallback string (i.e. "foo").

        :param str part: Part of the folder path definition.
        :returns: bool
        """
        return len(part) > 1 and part.startswith('"') and part.endswith('"')

    def is_combined_part(self, part):
        """Check if a part of a folder path definition combines placeholders
        with each other or other text (i.e. %year-%month).

        :param str part: Part of the folder path definition.
        :returns: bool
        """
        return '%' in part and not self.is_fallback_string(part)

    def get_folder_path_mask(self, part):
        """Returns the mask of a placeholder used within %custom or combined
        with other placeholders in a folder (i.e. %year-%month).

        :param str part: Name of the placeholder (i.e. month from %month).
        :returns: str
        """
        config = load_config()
        config_directory = self.default_folder_path_definition
        if 'Directory' in config:
            config_directory = config['Directory']

        if part in config_directory:
            return config_directory[part]
        elif part in ('city', 'state', 'country'):
            return '%{}'.format(part)
        return ''

    def get_folder_path(self, metadata, path_parts=None):
        """Given a media's metadata this function returns the folder path as a string.

        :param dict metadata: Metadata dictionary.
        :returns: str
        """
        if path_parts is None:
            path_parts = self.get_folder_path_definition()
        path = []
        for path_part in path_parts:
            # We support fallback values so that
            #  'album|city|"Unknown Location"
            #  %album|%city|"Unknown Location" results in
            #  My Album - when an album exists
            #  Sunnyvale - when no album exists but a city exists
            #  Unknown Location - when neither an album nor location exist
            # A folder which combines placeholders (i.e. %album - %month) is
            #  only used if all of them have a value. If no fallback does we
            #  use the first one which has any value. gh-534
            # An unknown location has no value as well, "Unknown Location" is
            #  only used without a fallback which has one. gh-245 gh-397
            partial_path = None
            unknown_location = None
            for position, this_part in enumerate(path_part):
                part, mask = this_part
                if self.is_combined_part(part):
                    this_path, values = self.parse_combined_part(
                        part, metadata)
                    complete = all(values)
                else:
                    this_path = self.get_dynamic_path(part, mask, metadata)
                    complete = True
                if (position < len(path_part) - 1 and
                        self.is_location_unknown(part, mask, metadata)):
                    if unknown_location is None:
                        unknown_location = this_path
                    continue
                if (complete and (this_path or (
                        # %location|"" is no folder
                        unknown_location and
                        self.is_fallback_string(part)))):
                    path.append(this_path.strip())
                    # We break as soon as we have a value to append
                    # Else we continue for fallbacks
                    break
                if this_path and partial_path is None:
                    partial_path = this_path
            else:
                if partial_path or unknown_location:
                    path.append((partial_path or unknown_location).strip())
        # Values come from metadata, i.e. an album. A / makes a subfolder
        #  but . and .. must not leave the folder.
        folders = []
        for folder in path:
            # i.e. a line break in an album
            folder = CONTROL_CHARACTERS.sub(' ', folder).strip()
            for part in re.split(r'[/\\]', folder):
                if len(os.fsencode(part)) > MAXIMUM_FOLDER_BYTES:
                    part = shorten(part, SHORTENED_BYTES)
                if part.strip() not in ('', '.', '..'):
                    folders.append(part)
        if not folders:
            # i.e. %album for a file without an album
            return ''
        return os.path.join(*folders)

    def get_place_name(self, metadata):
        """The name of the place of a file. It is needed several times for a
        file and one which is not found is not in the database, each time was
        a request to MapQuest."""
        position = (metadata['latitude'], metadata['longitude'])
        # The next file asks again, it can have been a problem of the network
        if (self.last_place is None or self.last_place[0] is not metadata or
                self.last_place[1] != position):
            self.last_place = (
                metadata, position, geolocation.place_name(*position))
        return self.last_place[2]

    def is_location_unknown(self, part, mask, metadata):
        """Whether a part of a folder contains the name of a place and the
        file has no location or it was not found.

        :returns: bool
        """
        if self.is_fallback_string(part):
            return False
        names = [part] + re.findall('%([a-z_]+)',
                                    mask if part == 'custom' else part)
        if not any(name in ('location', 'city', 'state', 'country')
                   for name in names):
            return False
        place_name = self.get_place_name(metadata)
        return place_name.get('default') == geolocation.__DEFAULT_LOCATION__

    def get_dynamic_path(self, part, mask, metadata):
        """Parse a specific folder's name given a mask and metadata.

        :param part: Name of the part as defined in the path (i.e. date from %date)
        :param mask: Mask representing the template for the path (i.e. %city %state
        :param metadata: Metadata dictionary.
        :returns: str
        """

        # Each part has its own custom logic and we evaluate a single part and return
        #  the evaluated string.
        if part == 'custom':
            return self.parse_custom_mask(mask, metadata)[0]
        elif self.is_combined_part(part):
            return self.parse_combined_part(part, metadata)[0]
        elif part == 'date':
            config = load_config()
            # If Directory is in the config we assume full_path and its
            #  corresponding values (date, location) are also present
            config_directory = self.default_folder_path_definition
            if('Directory' in config):
                config_directory = config['Directory']
            date_mask = ''
            if 'date' in config_directory:
                date_mask = config_directory['date']
            return self.format_date(date_mask, metadata)
        elif part in ('day', 'month', 'year'):
            return self.format_date(mask, metadata)
        elif part in ('location', 'city', 'state', 'country'):
            place_name = self.get_place_name(metadata)

            location_parts = re.findall('(%[^%]+)', mask)
            parsed_folder_name = self.parse_mask_for_location(
                mask,
                location_parts,
                place_name,
            )
            return parsed_folder_name
        elif part in ('album', 'camera_make', 'camera_model', 'extension'):
            if metadata[part]:
                return metadata[part]
        elif self.is_fallback_string(part):
            # Fallback string
            return part[1:-1]

        return ''

    def parse_custom_mask(self, mask, metadata):
        """Replace each placeholder in a mask (i.e. %month, %location) with
        its value using the mask of the placeholder.

        :param str mask: Mask with placeholders and other text.
        :param dict metadata: Metadata dictionary.
        :returns: tuple of the folder name and the list of values.
        """
        values = []

        def replace(match):
            value = self.get_dynamic_path(
                match.group(1),
                self.get_folder_path_mask(match.group(1)),
                metadata
            )
            values.append(value)
            return value

        folder = re.sub(r'%([a-z_]+)', replace, mask)
        return (folder, values)

    def parse_combined_part(self, part, metadata):
        """Evaluate a folder which combines placeholders (i.e. %year-%month).

        :param str part: Part of the folder path definition.
        :param dict metadata: Metadata dictionary.
        :returns: tuple of the folder name, which is '' if none of the
            placeholders has a value so a fallback is used, and the list of
            values.
        """
        folder, values = self.parse_custom_mask(part, metadata)
        if values and not any(values):
            folder = ''
        return (folder, values)

    def parse_mask_for_location(self, mask, location_parts, place_name):
        """Takes a mask for a location and interpolates the actual place names.

        Given these parameters here are the outputs.

        mask=%city
        location_parts=[('%city','%city','city')]
        place_name={'city': u'Sunnyvale'}
        output=Sunnyvale

        mask=%city-%state
        location_parts=[('%city-','%city','city'), ('%state','%state','state')]
        place_name={'city': u'Sunnyvale', 'state': u'California'}
        output=Sunnyvale-California

        mask=%country
        location_parts=[('%country','%country','country')]
        place_name={'default': u'Sunnyvale', 'city': u'Sunnyvale'}
        output=Sunnyvale


        :param str mask: The location mask in the form of %city-%state, etc
        :param list location_parts: A list of tuples in the form of
            [('%city-', '%city', 'city'), ('%state', '%state', 'state')]
        :param dict place_name: A dictionary of place keywords and names like
            {'default': u'California', 'state': u'California'}
        :returns: str
        """
        found = False
        folder_name = mask
        for loc_part in location_parts:
            # We assume the search returns a tuple of length 2.
            # If not then it's a bad mask in config.ini.
            # loc_part = '%country-random'
            # component_full = '%country-random'
            # component = '%country'
            # key = 'country
            component_full, component, key = re.search(
                '((%([a-z]+))[^%]*)',
                loc_part
            ).groups()

            if(place_name.get(key)):
                found = True
                replace_target = component
                replace_with = place_name[key]
            else:
                replace_target = component_full
                replace_with = ''

            folder_name = folder_name.replace(
                replace_target,
                replace_with,
            )

        if(not found and folder_name == ''):
            folder_name = (place_name.get('default') or
                           geolocation.__DEFAULT_LOCATION__)

        return folder_name

    def process_checksum(self, _file, allow_duplicate, checksum=None):
        db = Db.shared()
        if checksum is None:
            checksum = db.checksum(_file)

        # If duplicates are not allowed then we check if we've seen this file
        #  before via checksum. We also check that the file exists at the
        #   location we believe it to be.
        # If we find a checksum match but the file doesn't exist where we
        #  believe it to be then we write a debug log and proceed to import.
        checksum_file = db.get_hash(checksum)
        if(allow_duplicate is False and checksum_file is not None):
            if(os.path.isfile(checksum_file)):
                log.info('%s already at %s.' % (
                    _file,
                    checksum_file
                ))
                self.skipped_as_duplicate = True
                self.duplicate_of = checksum_file
                return None
            else:
                log.info('%s matched checksum but file not found at %s.' % (
                    _file,
                    checksum_file
                ))
        return checksum

    def get_destination_path(self, _file, destination, metadata,
                             checksum=None, live_photo_video=None,
                             copy_checksum=None):
        """Get the path of a file in the library.

        A different file with the same name, i.e. a photo of another camera
        taken in the same second, is never replaced: -1, -2, ... is added to
        the name. The file itself, a file with the same content or the copy
        of the file which was imported before (with --allow-duplicates) keep
        it.

        :param str _file: Path of the file.
        :param str destination: Folder of the library.
        :param dict metadata: Metadata of the file.
        :param str checksum: Checksum of the file, to find its copy.
        :param str live_photo_video: Video of the Live Photo. It gets the
            name of the photo, so the name must be free for both.
        :param str copy_checksum: Checksum of the copy which was prepared,
            see get_free_path().
        :returns: str or None if the path would be outside of the library
        """
        dest_path = os.path.normpath(os.path.join(
            destination,
            self.get_folder_path(metadata),
            self.get_file_name(metadata),
        ))
        library = os.path.abspath(destination)
        absolute_path = os.path.abspath(dest_path)
        if os.path.commonpath([library, absolute_path]) != library:
            # i.e. [File] name=%original_name with an absolute original name
            log.error('Not importing %s, its path %s is outside of %s' % (
                _file, dest_path, destination))
            return None

        return self.get_free_path(
            _file, dest_path, checksum, live_photo_video, copy_checksum)

    def get_free_path(self, _file, dest_path, checksum=None,
                      live_photo_video=None, copy_checksum=None):
        """dest_path or, when a different file has it, the path with -1, -2,
        ... added to the name.

        :param str copy_checksum: Checksum of the copy which was prepared. A
            file with it is the copy of an import which was killed before
            its checksums were written, not another photo.
        :returns: str
        """
        # Its copy has metadata written to it, i.e. its original name
        imported_path = Db.shared().get_hash(checksum) if checksum else None

        def is_taken(candidate):
            if (os.path.exists(candidate) and
                    not self.is_same_file(_file, candidate) and
                    not (imported_path and
                         self.is_same_file(imported_path, candidate)) and
                    not filecmp.cmp(_file, candidate, shallow=False) and
                    not (copy_checksum and
                         Db.shared().checksum(candidate) == copy_checksum)):
                return True
            return (live_photo_video is not None and
                    self.has_video_of_other_live_photo(
                        candidate, live_photo_video))

        base, extension = os.path.splitext(dest_path)
        candidate = dest_path
        count = 0
        while is_taken(candidate):
            count += 1
            candidate = '%s-%d%s' % (base, count, extension)
        return candidate

    def has_video_of_other_live_photo(self, photo_dest_path, video_path):
        """Whether the place of a Live Photo's video next to its photo has
        the video of another one, i.e. of an earlier edit of the photo: each
        edit has a new content identifier.
        """
        existing = self.get_live_photo_video_path(photo_dest_path, video_path)
        if (not os.path.exists(existing) or
                filecmp.cmp(video_path, existing, shallow=False)):
            return False
        return (self.get_content_identifier(self.get_video(existing)) !=
                self.get_content_identifier(self.get_video(video_path)))

    def process_file(self, _file, destination, media, **kwargs):
        self.skipped_as_duplicate = False
        self.duplicate_of = None
        self.imported_sidecars = []
        move = False
        if('move' in kwargs):
            move = kwargs['move']

        allow_duplicate = False
        if('allowDuplicate' in kwargs):
            allow_duplicate = kwargs['allowDuplicate']

        # What was prepared for the file, only if it did not change since
        prepared = kwargs.get('prepared')
        if prepared is not None and not prepared.is_current():
            prepared = None

        metadata = media.get_metadata()

        if(not media.is_valid()):
            print('%s is not a valid media file. Skipping...' % _file)
            return

        checksum = self.process_checksum(
            _file, allow_duplicate, prepared.checksum if prepared else None)
        if(checksum is None):
            log.info('Original checksum returned None for %s. Skipping...' %
                     _file)
            if self.skipped_as_duplicate:
                # Its sidecars join the copy in the library, i.e. edits
                #  saved after the photo was imported.
                self.imported_sidecars = self.process_sidecars_of_duplicate(
                    _file, self.duplicate_of, move)
            return

        # Run `before()` for every loaded plugin and if any of them raise an exception
        #  then we skip importing the file and log a message.
        plugins_run_before_status = self.plugins.run_all_before(_file, destination)
        if(plugins_run_before_status is False):
            log.warn('At least one plugin pre-run failed for %s' % _file)
            return

        if kwargs.get('dest_path'):
            # The path is given, i.e. for the video of a Live Photo which
            #  follows its photo. A different file there is not replaced.
            dest_path = os.path.normpath(kwargs['dest_path'])
            if kwargs.get('find_free_path'):
                dest_path = self.get_free_path(
                    _file, dest_path, checksum,
                    copy_checksum=prepared.copy_checksum if prepared else None)
            elif (os.path.exists(dest_path) and
                    not self.is_same_file(_file, dest_path) and
                    not filecmp.cmp(_file, dest_path, shallow=False)):
                print('%s was not imported since a different file exists at %s' % (_file, dest_path))
                return
        else:
            dest_path = self.get_destination_path(
                _file, destination, metadata, checksum,
                kwargs.get('live_photo_video'),
                prepared.copy_checksum if prepared else None)
            if dest_path is None:
                return
        dest_directory = os.path.dirname(dest_path)

        # If source and destination are identical then
        #  we should not write the file. gh-210
        # An updated file whose name and folder do not change stays where
        #  it is.
        same_path = self.is_same_file(_file, dest_path)
        if same_path and move is not True:
            print('Final source and destination path should not be identical')
            return

        self.create_directory(dest_directory)

        content_checksum = None
        if(move is True):
            # When moving we write the original name to the file itself
            #  since it does not remain at the source.
            if not constants.dry_run:
                media.set_original_name(
                    self.recorded_original_name(metadata, _file))

            if not same_path:
                stat = os.stat(_file)
                # Move the processed file into the destination directory
                self._file_operation('move', _file, dest_path)

                if not constants.dry_run:
                    os.utime(dest_path, (stat.st_atime, stat.st_mtime))
                else:
                    print(f"[DRY-RUN] Would set utime for: {dest_path}")

                self.imported_sidecars = self.process_sidecars(
                    _file, dest_path, move=True)
        else:
            # Copy the source as is so it is not modified in any way,
            #  not even its ctime. gh-533
            content_checksum = self.place_prepared_copy(
                prepared, media, _file, dest_path)
            if content_checksum is None:
                self._file_operation('copy', _file, dest_path)

            # Write the metadata to the copy and then set the utime on it
            #  based on metadata.
            if not constants.dry_run:
                if content_checksum is None:
                    self.write_metadata_to_copy(
                        media, _file, dest_path, checksum)
                self.set_utime_from_metadata(metadata, dest_path)
            else:
                print(f"[DRY-RUN] Would set utime from metadata for: {dest_path}")

            self.imported_sidecars = self.process_sidecars(
                _file, dest_path, move=False)

        # Written periodically and at the end of the run, writing a large
        #  hash db for each file is slow
        db = Db.shared()
        if move is True:
            # The checksums of the file, i.e. of the source it was imported
            #  from to find duplicates, belong to its new path.
            db.move_hashes(_file, dest_path)
        if content_checksum is None:
            # The ones of a prepared copy were added with it
            db.add_hash(checksum, dest_path)
            if not constants.dry_run:
                # The metadata written to the file changed its content, its
                #  checksum is used to verify it.
                content_checksum = db.checksum(dest_path)
                if content_checksum != checksum:
                    db.add_hash(content_checksum, dest_path)
        db.update_hash_db(periodically=True)

        # Run `after()` for every loaded plugin and if any of them raise an exception
        #  then we skip importing the file and log a message.
        plugins_run_after_status = self.plugins.run_all_after(
            _file, destination, dest_path, metadata, updated=move is True)
        if(plugins_run_after_status is False):
            log.warn('At least one plugin pre-run failed for %s' % _file)
            return


        return dest_path

    def get_content_identifier(self, media):
        """Get the identifier which Apple writes to the photo and the video
        of a Live Photo.

        :param media: Media object of the file.
        :returns: str or None
        """
        exif = media.get_exiftool_attributes()
        if not exif:
            return None
        for key in self.content_identifier_keys:
            if exif.get(key):
                return str(exif[key])
        return None

    def find_live_photo_video(self, photo_path, media, with_media=False):
        """Find the video of an Apple Live Photo: a video in the same
        directory with the same name, ignoring case, and the same content
        identifier as the photo, i.e. IMG_1234.MOV for IMG_1234.HEIC. gh-474

        :param str photo_path: Path of the photo.
        :param media: Media object of the photo.
        :param bool with_media: Also return the Video object of the video,
            which read its metadata already, to use it for the video.
        :returns: str path of the video or None, a tuple of it and the
            Video object with with_media
        """
        found = self._find_live_photo_video(photo_path, media)
        if with_media:
            return found
        return found[0]

    def _find_live_photo_video(self, photo_path, media):
        if not isinstance(media, Photo):
            return None, None

        # The identifier of the photo is only read when there is a video
        #  with the same name.
        candidates = self.get_live_photo_candidates(photo_path)
        if not candidates:
            return None, None

        content_identifier = self.get_content_identifier(media)
        if content_identifier is None:
            return None, None
        for path in candidates:
            video = self.get_video(path)
            if (video.is_valid() and
                    self.get_content_identifier(video) == content_identifier):
                return path, video
        return None, None

    def get_live_photo_candidates(self, photo_path):
        """The videos next to a photo with its name, one of them can be the
        video of a Live Photo.

        :returns: list of paths, sorted
        """
        name, extension = os.path.splitext(os.path.basename(photo_path))
        if extension[1:].lower() not in Photo.extensions:
            return []
        directory = os.path.dirname(photo_path)
        candidates = []
        for entry in self.list_directory(directory).get(name.lower(), []):
            extension = os.path.splitext(entry)[1][1:].lower()
            if extension in self.live_photo_video_extensions:
                path = os.path.join(directory, entry)
                if os.path.isfile(path):
                    candidates.append(path)
        return sorted(candidates)

    def get_video(self, path):
        """The Video object of a file, the one which read its metadata
        already if it was prepared."""
        if self.prefetcher is not None:
            prepared = self.prefetcher.peek(path)
            if (prepared is not None and prepared.is_current() and
                    isinstance(prepared.media, Video)):
                return prepared.media
        return Video(path)

    def find_live_photo_photo(self, video_path):
        """Find the photo of the video of an Apple Live Photo, the reverse
        of find_live_photo_video(): i.e. IMG_1234.HEIC for IMG_1234.MOV.

        :param str video_path: Path of the video.
        :returns: str path of the photo or None
        """
        extension = os.path.splitext(video_path)[1][1:].lower()
        if extension not in self.live_photo_video_extensions:
            return None

        # The identifier of the video is only read when there is a photo
        #  with the same name.
        base = os.path.splitext(os.path.basename(video_path))[0].lower()
        directory = os.path.dirname(video_path)
        candidates = []
        for entry in self.list_directory(directory).get(base, []):
            if os.path.splitext(entry)[1][1:].lower() in Photo.extensions:
                path = os.path.join(directory, entry)
                if os.path.isfile(path):
                    candidates.append(path)
        if not candidates:
            return None

        video = self.get_video(video_path)
        if not video.is_valid():
            return None
        content_identifier = self.get_content_identifier(video)
        if content_identifier is None:
            return None
        for path in sorted(candidates):
            photo = Photo(path)
            if (photo.is_valid() and
                    self.get_content_identifier(photo) == content_identifier):
                return path
        return None

    def get_live_photo_video_path(self, photo_dest_path, video_path):
        """Path of the video of a Live Photo next to its photo in the
        library, with the name of the photo: 2021-05-01_12-00-00-img_1234.mov
        for 2021-05-01_12-00-00-img_1234.heic.

        :param str photo_dest_path: Path of the photo in the library.
        :param str video_path: Path of the video.
        :returns: str
        """
        return os.path.join(
            os.path.dirname(photo_dest_path),
            self.get_sidecar_name(
                os.path.basename(photo_dest_path), video_path, False)
        )

    def get_sidecar_extensions(self):
        """Get the extensions of sidecar files which are imported with the
        file they belong to. Set in the [Sidecars] section of config.ini,
        an empty list disables it.

        :returns: set of lowercase extensions without a dot
        """
        config = load_config()
        if 'Sidecars' in config and 'extensions' in config['Sidecars']:
            return {
                extension.strip().lstrip('.').lower()
                for extension in config['Sidecars']['extensions'].split(',')
                if extension.strip()
            }
        return set(self.default_sidecar_extensions)

    def list_directory(self, directory):
        """List the files of a directory, indexed by their lowercase name
        without the extension: {'img_1234': ['IMG_1234.CR3', 'IMG_1234.xmp'],
        'img_1234.cr3': ['IMG_1234.CR3.xmp']}. The index is cached until the
        directory changes since it is needed for each file in it, looking up
        a name must not depend on the number of files in the directory.

        :param str directory: Path of the directory.
        :returns: dict of lists of file names, sorted
        """
        try:
            modified = os.stat(directory).st_mtime_ns
        except OSError:
            return {}
        cached = self.directory_listings.get(directory)
        if cached is None or cached[0] != modified:
            index = {}
            for entry in sorted(os.listdir(directory)):
                base = os.path.splitext(entry)[0].lower()
                index.setdefault(base, []).append(entry)
            cached = (modified, index)
            self.directory_listings[directory] = cached
        return cached[1]

    def get_directory_modified(self, path):
        """Get the modification time of the directory of a file, to pass to
        update_directory_listing() after changing the file.

        :param str path: Path of the file.
        :returns: int in nanoseconds or None
        """
        try:
            return os.stat(os.path.dirname(path)).st_mtime_ns
        except OSError:
            return None

    def update_directory_listing(self, path, exists, modified_before):
        """Update the cached listing of the directory of a file which was
        added or removed by us, so it does not have to be read again for the
        next file, i.e. when each file is moved to the trash after its
        import.

        The listing is only updated if it was current right before our
        change. Otherwise another program changed the directory as well, i.e.
        a sidecar was added while importing, and the listing is read again
        the next time.

        :param str path: Path of the file.
        :param bool exists: Whether the file was added or removed.
        :param int modified_before: Modification time of the directory
            before the change, from get_directory_modified().
        """
        directory, name = os.path.split(path)
        cached = self.directory_listings.get(directory)
        if cached is None:
            return
        try:
            modified = os.stat(directory).st_mtime_ns
        except OSError:
            del self.directory_listings[directory]
            return
        if cached[0] != modified_before:
            del self.directory_listings[directory]
            return
        index = cached[1]
        base = os.path.splitext(name)[0].lower()
        entries = index.get(base, [])
        if exists and name not in entries:
            index[base] = sorted(entries + [name])
        elif not exists and name in entries:
            entries.remove(name)
            if not entries:
                del index[base]
        self.directory_listings[directory] = (modified, index)

    def find_sidecars(self, file_path):
        """Find the sidecar files of a file in the same directory with the
        same name, ignoring case: IMG_1234.xmp or IMG_1234.CR3.xmp for
        IMG_1234.CR3.

        :param str file_path: Path of the file.
        :returns: list of tuples of the path of the sidecar file and whether
            its name includes the extension of the file (IMG_1234.CR3.xmp)
        """
        extensions = self.get_sidecar_extensions()
        if not extensions:
            return []

        directory, name = os.path.split(file_path)
        index = self.list_directory(directory)
        stem = os.path.splitext(name)[0].lower()
        candidates = [(entry, True) for entry in index.get(name.lower(), [])]
        candidates += [(entry, False) for entry in index.get(stem, [])]
        sidecars = []
        for entry, full_name_style in sorted(candidates):
            if os.path.splitext(entry)[1][1:].lower() not in extensions:
                continue
            path = os.path.join(directory, entry)
            if os.path.isfile(path):
                sidecars.append((path, full_name_style))
        return sidecars

    def is_sidecar_shared(self, sidecar, file_path):
        """Check if another supported file than file_path uses the sidecar,
        i.e. IMG_1234.xmp for IMG_1234.CR3 and IMG_1234.JPG.

        :param str sidecar: Path of the sidecar file.
        :param str file_path: Path of the file it was imported with.
        :returns: bool
        """
        supported_extensions = set()
        for cls in get_all_subclasses(Base):
            supported_extensions.update(cls.extensions)

        # IMG_1234 for IMG_1234.xmp or IMG_1234.CR3 for IMG_1234.CR3.xmp
        sidecar_base = os.path.splitext(os.path.basename(sidecar))[0].lower()
        directory = os.path.dirname(sidecar)
        index = self.list_directory(directory)
        # IMG_1234.JPG for IMG_1234.xmp, IMG_1234.CR3 for IMG_1234.CR3.xmp
        candidates = index.get(sidecar_base, []) + [
            entry
            for entry in index.get(os.path.splitext(sidecar_base)[0], [])
            if entry.lower() == sidecar_base
        ]
        for entry in candidates:
            extension = os.path.splitext(entry)[1][1:].lower()
            if extension not in supported_extensions:
                continue
            path = os.path.join(directory, entry)
            if os.path.isfile(path) and not self.is_same_file(path, file_path):
                return True
        return False

    def get_sidecar_name(self, file_name, sidecar, full_name_style):
        """Name of a sidecar file for a file named file_name in the library.
        Its extension has the case of the file's extension.

        :param str file_name: Name of the file in the library.
        :param str sidecar: Path of the sidecar file.
        :param bool full_name_style: The name includes the extension of the
            file (IMG_1234.CR3.xmp).
        :returns: str
        """
        extension = os.path.splitext(sidecar)[1][1:]
        if os.path.splitext(file_name)[1].isupper():
            extension = extension.upper()
        else:
            extension = extension.lower()
        base = file_name if full_name_style else os.path.splitext(file_name)[0]
        return '{}.{}'.format(base, extension)

    def process_sidecars_of_duplicate(self, _file, library_path, move):
        """Bring the sidecar files of a file which was imported before
        next to its copy in the library, i.e. the edits of a photo saved
        after the photo was imported.

        A sidecar is only added when the copy has no sidecar with its
        extension yet. The same sidecar counts as imported, a different
        one is not imported and reported: the one in the library may
        contain newer edits.

        :param str _file: Path of the file which was imported before.
        :param str library_path: Path of its copy in the library.
        :param bool move: Move the sidecar files instead of copying them.
        :returns: list of paths of the sidecar files which were imported
        """
        imported = []
        library_sidecars = self.find_sidecars(library_path)
        for sidecar, full_name_style in self.find_sidecars(_file):
            extension = os.path.splitext(sidecar)[1][1:].lower()
            existing = [
                path for path, _ in library_sidecars
                if os.path.splitext(path)[1][1:].lower() == extension
            ]
            if not existing:
                imported += self.process_sidecars(
                    _file, library_path, move,
                    sidecars=[(sidecar, full_name_style)])
                continue
            if not any(self.is_same_file(sidecar, path) or
                       filecmp.cmp(sidecar, path, shallow=False)
                       for path in existing):
                print('Sidecar %s was not imported since %s was imported before with a different sidecar %s' % (sidecar, _file, existing[0]))
                continue
            # The same sidecar is in the library already
            if (move and not self.is_sidecar_shared(sidecar, _file) and
                    not any(self.is_same_file(sidecar, path)
                            for path in existing)):
                self._file_operation('remove', sidecar)
            imported.append(sidecar)
        return imported

    def process_sidecars(self, _file, dest_path, move, sidecars=None):
        """Copy or move the sidecar files of _file next to dest_path so
        edits (i.e. in .xmp or .aae files) stay with the file. gh-341

        A sidecar which another file still uses (i.e. by IMG_1234.CR3 and
        IMG_1234.JPG) is copied instead of moved. A different file which
        exists at the destination is not replaced.

        :param str _file: Path of the file which was imported.
        :param str dest_path: Path of the file in the library.
        :param bool move: Move the sidecar files instead of copying them.
        :param list sidecars: The sidecars to process, as find_sidecars()
            returns them; all sidecars of _file by default.
        :returns: list of paths of the sidecar files which were imported
        """
        imported = []
        if sidecars is None:
            sidecars = self.find_sidecars(_file)
        for sidecar, full_name_style in sidecars:
            dest_sidecar = os.path.join(
                os.path.dirname(dest_path),
                self.get_sidecar_name(
                    os.path.basename(dest_path), sidecar, full_name_style)
            )
            if self.is_same_file(sidecar, dest_sidecar):
                continue

            keep_source = move and self.is_sidecar_shared(sidecar, _file)
            if os.path.exists(dest_sidecar):
                if not filecmp.cmp(dest_sidecar, sidecar, shallow=False):
                    print('Sidecar %s was not imported since a different file exists at %s' % (sidecar, dest_sidecar))
                    continue
                # The same sidecar was imported with another file already
                if move and not keep_source:
                    self._file_operation('remove', sidecar)
                imported.append(sidecar)
                continue

            stat = os.stat(sidecar)
            operation = 'move' if move and not keep_source else 'copy'
            self._file_operation(operation, sidecar, dest_sidecar)
            if not constants.dry_run:
                os.utime(dest_sidecar, (stat.st_atime, stat.st_mtime))
            imported.append(sidecar)
        return imported

    def batch_tags_of_copy(self, media, copy, source, checksum):
        """Collect the tags for the copy of a file: the deferred changes, its
        original name and its checksum.

        :param media: The media object of the source file.
        :param copy: The media object of the copy.
        :param str checksum: The one of the source file.
        :returns: bool whether all changes were collected
        """
        copy.batch_writes()
        complete = media.write_deferred(copy.source, copy)
        copy.set_original_name(
            self.recorded_original_name(media.get_metadata(), source))
        # A copy which is not changed has the checksum itself. A checksum in
        #  the source is replaced: it is the one of another file, i.e. of the
        #  photo this one was cropped from, which would be taken for a
        #  duplicate of this one. gh-311
        if copy.batched_tags or (isinstance(media, Media) and
                                 media.get_original_checksum() is not None):
            copy.set_original_checksum(checksum)
        return complete

    def get_tags_of_copy(self, media, source, checksum):
        """The tags which write_metadata_to_copy() writes to the copy of a
        file. Nothing is written.

        :returns: tuple of the dict of the tags and whether all changes are
            in it
        """
        copy = media.for_copy(source)
        complete = self.batch_tags_of_copy(media, copy, source, checksum)
        return dict(copy.batched_tags or {}), complete

    def place_prepared_copy(self, prepared, media, source, dest_path):
        """Move the copy of a file which was written ahead (see
        elodie.prefetch) to its place, if it is what would be written now.
        Its checksums are added to the hash db.

        :returns: str the checksum of the copy, None if it was not used
        """
        if (prepared is None or prepared.copy_path is None or
                constants.dry_run or prepared.media is not media or
                # A plugin may have changed the source
                not prepared.is_current() or
                self.get_tags_of_copy(media, source, prepared.checksum) !=
                (prepared.tags, True)):
            return None
        try:
            self._file_operation('place', prepared.copy_path, dest_path)
        except OSError as e:
            # i.e. a folder of the library on another disk
            log.info('Could not use the prepared copy of %s: %s' % (source, e))
            return None
        except KeyboardInterrupt:
            # The copy can be at its place already
            if not os.path.exists(prepared.copy_path):
                self.add_hashes_of_copy(prepared, dest_path)
            raise
        # Now and not when the import of the file is finished: when it is
        #  stopped before (i.e. Ctrl-C), the next import would not know the
        #  copy and make another one.
        self.add_hashes_of_copy(prepared, dest_path)
        prepared.copy_path = None
        return prepared.copy_checksum

    @staticmethod
    def add_hashes_of_copy(prepared, dest_path):
        """The checksum of the source finds duplicates, the one of the copy
        verifies it."""
        db = Db.shared()
        db.add_hash(prepared.checksum, dest_path)
        if prepared.copy_checksum != prepared.checksum:
            db.add_hash(prepared.copy_checksum, dest_path)

    def write_metadata_to_copy(self, media, source, dest_path, checksum):
        """Write changes to the metadata of the source file which were
        deferred (e.g. import with --location) and its name to its copy.

        If the file already had an original name it is kept.

        :param media: The media object of the source file.
        :param str source: Path of the source file.
        :param str dest_path: Path of the copy.
        :param str checksum: Checksum of the source file.
        """
        # The copy has the permissions of the source which may be read-only.
        dest_mode = os.stat(dest_path).st_mode
        if not dest_mode & S_IWUSR:
            os.chmod(dest_path, dest_mode | S_IWUSR)

        # The copy is not read again, it has the metadata of the source, and
        #  it is written once: ExifTool rewrites the whole file for each
        #  write.
        copy = media.for_copy(dest_path)
        deferred = bool(media.deferred_writes)
        status = self.batch_tags_of_copy(media, copy, source, checksum)
        tags = dict(copy.batched_tags or {})
        written = copy.write_batched()
        if isinstance(media, Photo) and (
                written is False or self.has_read_problem(media)):
            written = self.repair_copy(copy, tags, source, dest_path, written)
        if deferred and not (status and written):
            log.error('Could not write all metadata to %s' % dest_path)

    def has_read_problem(self, media):
        """Whether ExifTool found the file damaged when it read it. Only
        used for a file it did not have to write to, i.e. one which has its
        original name already.
        """
        attributes = media.get_exiftool_attributes() or {}
        return any('corrupted' in str(attributes.get(key, ''))
                   for key in ('ExifTool:Warning', 'ExifTool:Error'))

    def repair_copy(self, copy, tags, source, dest_path, written):
        """Repair the copy of a damaged file in the library and write its
        metadata again. The source is not changed.

        A file which cannot be repaired is imported like it is, that is
        better than not having it.

        :param dict tags: The tags which could not be written.
        :returns: bool, True if the metadata is in the copy.
        """
        try:
            removed = repair.repair(dest_path)
        except (OSError, ValueError) as e:
            log.info('Could not repair %s: %s' % (dest_path, e))
            removed = None
        if removed is None:
            if written is False:
                log.error('%s is damaged and was imported as it is, its '
                          'metadata cannot be written' % source)
            return written
        log.all('Repaired %s, removed %d stray bytes after its end: %s' % (
            dest_path, len(removed), removed.hex()))
        if written is not False:
            return written
        copy.batched_tags = tags
        return copy.write_batched()

    def set_utime_from_metadata(self, metadata, file_path):
        """ Set the modification time on the file based on the file name.
        """

        # Initialize date taken to what's returned from the metadata function.
        # If the folder and file name follow a time format of
        #   YYYY-MM-DD_HH-MM-SS-IMG_0001.JPG then we override the date_taken
        date_taken = metadata['date_taken']
        base_name = metadata['base_name']
        year_month_day_match = re.search(
            r'^(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})',
            base_name
        )
        if(year_month_day_match is not None):
            (year, month, day, hour, minute, second) = year_month_day_match.groups()
            date_taken = time.strptime(
                '{}-{}-{} {}:{}:{}'.format(year, month, day, hour, minute, second),
                '%Y-%m-%d %H:%M:%S'
            )

            # The date in the file name is the one of date_taken, a local
            #  date (see elodie.dates).
            if not constants.dry_run:
                os.utime(file_path,
                         (time.time(), dates.to_timestamp(date_taken)))
            else:
                print(f"[DRY-RUN] Would set utime from date pattern for: {file_path}")
        else:
            # date_taken is a local date, see elodie.dates
            date_taken_in_seconds = dates.to_timestamp(date_taken)
            if not constants.dry_run:
                os.utime(file_path, (time.time(), (date_taken_in_seconds)))
            else:
                print(f"[DRY-RUN] Would set utime from metadata for: {file_path}")

    def should_exclude(self, path, regex_list=(), needs_compiled=False):
        if(len(regex_list) == 0):
            return False

        if(needs_compiled):
            compiled_list = []
            for regex in regex_list:
                compiled_list.append(re.compile(regex))
            regex_list = compiled_list

        return any(regex.search(path) for regex in regex_list)
