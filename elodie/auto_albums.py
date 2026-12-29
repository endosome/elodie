"""Rules that put an extra album on a photo while it is imported (or afterwards), i.e. "Screenshots".

The rules read the attributes exiftool reports (keys as "Group:Tag", see Media.get_exiftool_attributes()) and are a pure
function of them: the same file always gives the same answer, so a file that matches no rule needs no record. A file that
matched gets the album appended to its albums (never replacing them) and the marker below, which survives rewrites, moves
and restores and tells the next pass not to apply the rule a second time (an album the owner took the photo out of stays
out). The caller writes both; this module decides and merges.

Rules (each can be switched off, see AutoAlbumsConfig):
 tag    UserComment is exactly "Screenshot" (iOS and macOS write it), in EXIF or in XMP
 size   a PNG without camera data, no tag, whose pixel size is in a list of screen sizes (both orientations)
 tool   a PNG without camera data whose Software names a desktop screenshot tool
 name   the original file name matches a screenshot name pattern, and there is no camera data
 recording  off until a reliable signal is known
"""
import fnmatch
import os

#: Value of the marker tag XMP-elodie:AutoAlbums for the screenshot rule; the number changes when the rule does.
MARKER = 'screenshots-v1'
ALBUM_SEPARATOR = ';'

DEFAULT_SIZES = ('640x1136', '750x1334', '1242x2208', '1125x2436', '1170x2532', '1179x2556', '1284x2778', '1290x2796')
DEFAULT_TOOLS = ('Greenshot', 'gnome-screenshot', 'Shutter')
DEFAULT_NAMES = ('Screenshot_*', 'Screenshot *', 'Screenshot-*', 'Screen Shot *', 'screenshot-*', 'screen-shot-*',
                 'screenshot-from-*')


class AutoAlbumsConfig(object):
    """The settings of the [AutoAlbums] section of config.ini, with the defaults of the plan."""

    def __init__(self, album='Screenshots', tag=True, sizes=DEFAULT_SIZES, tools=DEFAULT_TOOLS, names=DEFAULT_NAMES,
                 recordings=False):
        self.album = album
        self.tag = tag
        self.sizes = tuple(sizes)
        self.tools = tuple(tools)
        self.names = tuple(names)
        self.recordings = recordings

    @classmethod
    def from_section(cls, section):
        """Build it from a configparser section (or any mapping); an empty album name means the feature is off."""
        if not section:
            return None

        def flag(key, default):
            value = str(section.get(key, str(default))).strip().lower()
            return value in ('1', 'true', 'yes', 'on')

        def items(key, default):
            value = section.get(key)
            if value is None:
                return default
            return tuple(part.strip() for part in str(value).split(',') if part.strip())

        album = str(section.get('screenshots_album', '')).strip()
        if not album:
            return None
        sizes = tuple(s.replace(' ', '').lower().replace('×', 'x') for s in items('screenshots_sizes', DEFAULT_SIZES))
        return cls(album=album, tag=flag('screenshots_tag', True), sizes=sizes,
                   tools=items('screenshots_tools', DEFAULT_TOOLS), names=items('screenshots_names', DEFAULT_NAMES),
                   recordings=flag('screenshots_recordings', False))


def _first(attributes, keys):
    for key in keys:
        if key in attributes and attributes[key] not in (None, ''):
            return attributes[key]
    return None


def has_camera(attributes):
    return _first(attributes, ('EXIF:Make', 'EXIF:Model', 'XMP:Make', 'XMP:Model', 'MakerNotes:Make')) is not None


def _is_png(attributes):
    return str(attributes.get('File:FileType', attributes.get('File:MIMEType', ''))).lower() in ('png', 'image/png')


def _size(attributes):
    width = _first(attributes, ('PNG:ImageWidth', 'File:ImageWidth', 'EXIF:ImageWidth', 'Composite:ImageWidth'))
    height = _first(attributes, ('PNG:ImageHeight', 'File:ImageHeight', 'EXIF:ImageHeight', 'Composite:ImageHeight'))
    if width is None or height is None:
        return None
    return '%sx%s' % (int(width), int(height))


def match(attributes, config, file_name=None):
    """The rule that makes this file a screenshot: 'tag', 'size', 'tool' or 'name'; None if no rule does.

    :param dict attributes: what exiftool reports for the file
    :param AutoAlbumsConfig config: the settings
    :param str file_name: the file's own name when XMP:OriginalFileName is not set
    """
    if config is None or not attributes:
        return None

    comment = _first(attributes, ('EXIF:UserComment', 'XMP:UserComment'))
    if config.tag and comment is not None and str(comment).strip() == 'Screenshot':
        return 'tag'

    camera = has_camera(attributes)
    if not camera and comment is None and _is_png(attributes):
        size = _size(attributes)
        if size is not None:
            for wanted in config.sizes:
                width, _, height = wanted.partition('x')
                if size in (wanted, '%sx%s' % (height, width)):
                    return 'size'
        software = str(_first(attributes, ('EXIF:Software', 'PNG:Software', 'XMP:CreatorTool', 'XMP:Software')) or '')
        if software and any(tool.lower() in software.lower() for tool in config.tools):
            return 'tool'

    if not camera:
        name = _first(attributes, ('XMP:OriginalFileName',)) or file_name
        if name:
            base = os.path.basename(str(name))
            if any(fnmatch.fnmatchcase(base, pattern) or fnmatch.fnmatchcase(base.lower(), pattern.lower())
                   for pattern in config.names):
                return 'name'
    return None


def already_applied(attributes):
    """True when the file carries the marker: the rule ran on it before and is not applied again."""
    marker = _first(attributes, ('XMP-elodie:AutoAlbums', 'XMP:AutoAlbums'))
    if marker is None:
        return False
    markers = marker if isinstance(marker, (list, tuple)) else str(marker).split(ALBUM_SEPARATOR)
    return MARKER in [str(m).strip() for m in markers]


def is_album_name_storable(name):
    """Check if an album name can be stored in a file. Elodie uses it as a
    folder name, it must not be a path, i.e. "../Trip" or "2024/Trip".
    """
    return (name == name.strip() and name not in ('', '.', '..') and
            ALBUM_SEPARATOR not in name and
            '/' not in name and '\\' not in name)


def merge_album(current, album):
    """The albums of the file with the new one appended (never replacing); None when it is there already.

    :param str current: the file's albums as stored, "A;B", or None
    """
    albums = [part.strip() for part in str(current).split(ALBUM_SEPARATOR)] if current else []
    albums = [a for a in albums if a]
    if album in albums:
        return None
    return ALBUM_SEPARATOR.join(albums + [album])


def plan(attributes, config, file_name=None):
    """What to write for a file: None, or (merged album value or None if the album is there, marker value).

    A file that already has the marker, or matches no rule, gets nothing: no marker on a file the rule does not match.
    """
    if config is None or already_applied(attributes):
        return None
    if match(attributes, config, file_name) is None:
        return None
    current = _first(attributes, ('XMP-xmpDM:Album', 'XMP:Album'))
    return merge_album(current, config.album), MARKER
