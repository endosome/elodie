"""
The inbox of edits made in Immich.

Immich writes an edit of a description, position, date or tags to
``<original>.xmp``, next to the original, holding only the edited properties.
When the library is mounted writable for it (see the Readme), the plugin treats
that sidecar as an inbox: it writes the values into the file, checks them,
deletes the sidecar and asks Immich to read the file again. The file wins, the
sidecar has no baseline and is never merged.

A sidecar is hostile input: Immich can write to the folder and nothing else
is known about what it holds. It is only taken when it is a regular file with
one link, owned by the configured user, small, and holds nothing but the tags
Immich writes. Anything else stays where it is and is reported.
"""

import datetime
import json
import os
import re
import stat
import time

from elodie import dates
from elodie.external.pyexiftool import ExifTool, file_argument

#: Largest sidecar which is read, Immich writes a few hundred bytes.
MAX_SIDECAR_SIZE = 64 * 1024

#: Suffix of the sidecar while the plugin works on it. Immich's next edit
#: starts a new sidecar under the original name.
WORKING_SUFFIX = '.elodie-inbox'

#: The tags Immich writes (metadata.service.ts, handleSidecarWrite), as
#: ExifTool names them with the group of its first family. Writing
#: DateTimeOriginal to an XMP file also writes photoshop:DateCreated, which a
#: real Immich 3.4.0 sidecar showed (tests/files/plugins/immich-sidecar-v3.4.0.xmp).
IMMICH_TAGS = frozenset([
    'XMP:Description', 'XMP:ImageDescription', 'XMP:DateTimeOriginal',
    'XMP:DateCreated', 'XMP:GPSLatitude', 'XMP:GPSLongitude', 'XMP:Rating',
    'XMP:TagsList', 'XMP:XMPToolkit',
])

#: Groups of the information ExifTool adds about the file itself.
IGNORED_GROUPS = ('System:', 'File:', 'ExifTool:', 'Composite:')

#: Trees of the tags which the plugin writes itself from albums and people.
#: Tags in them are never taken from Immich's list, and the ones in the file
#: are kept.
OWN_TREES = ('Albums', 'People')

MAX_DESCRIPTION = 20000
MAX_TAG = 255
MAX_TAGS = 1000


class InboxRejected(Exception):
    """A sidecar which is not taken. The message says why."""


class InboxUnstorable(InboxRejected):
    """The file cannot store the edit (i.e. MKV, which ExifTool cannot write):
    the sidecar stays the only place which has it."""


class Edit:
    """The edits found in a sidecar, a field Immich did not edit is None."""

    def __init__(self):
        self.description = None
        #: naive datetime of the wall clock and its offset like +01:00
        self.date = None
        self.offset = None
        self.latitude = None
        self.longitude = None
        #: Immich's tags, a list of paths like "Trips/Sydney"
        self.tags = None
        #: Not applied, ratings are not synced
        self.rating = None

    def fields(self):
        return [name for name in ('description', 'date', 'latitude',
                                  'tags')
                if getattr(self, name) is not None]

    def has_position(self):
        return self.latitude is not None and self.longitude is not None


def sidecar_path(path):
    """The sidecar Immich writes for an original: the whole name and .xmp."""
    return path + '.xmp'


def check_sidecar(path, owner_uid):
    """Check the file of a sidecar before it is opened.

    :raises InboxRejected:
    """
    try:
        info = os.lstat(path)
    except OSError as e:
        raise InboxRejected('cannot be read: {}'.format(e)) from e
    if not stat.S_ISREG(info.st_mode):
        raise InboxRejected('is not a regular file')
    if info.st_nlink != 1:
        raise InboxRejected('has more than one link')
    if info.st_uid != owner_uid:
        raise InboxRejected('is owned by user {}, not {}'.format(
            info.st_uid, owner_uid))
    if info.st_size > MAX_SIDECAR_SIZE:
        raise InboxRejected('is larger than {} bytes'.format(
            MAX_SIDECAR_SIZE))


def as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def clean_text(value, limit, what):
    text = str(value)
    if len(text) > limit or '\x00' in text:
        raise InboxRejected('{} is too long or has a NUL'.format(what))
    return text


def parse_date(value):
    """Parse the date of a sidecar, i.e. "2025:01:02 08:15:00.000+01:00".

    :returns: tuple of the naive wall clock and the offset, None if the
        sidecar has none
    """
    match = re.match(
        r'^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?'
        r'(Z|[-+]\d{2}:?\d{2})?$', str(value).strip())
    if match is None:
        raise InboxRejected('has the date {!r}'.format(value))
    try:
        date = datetime.datetime(*[int(g) for g in match.groups()[:6]])
    except ValueError:
        raise InboxRejected('has the date {!r}'.format(value)) from None
    offset = match.group(7)
    if offset:
        delta = dates.parse_offset(offset)
        minutes = int(delta.total_seconds() // 60)
        sign = '-' if minutes < 0 else '+'
        offset = '{}{:02d}:{:02d}'.format(sign, abs(minutes) // 60,
                                          abs(minutes) % 60)
    return date, offset or None


def read_sidecar(path, owner_uid):
    """Read the edits of a sidecar.

    :returns: Edit
    :raises InboxRejected: if it must not be taken
    """
    check_sidecar(path, owner_uid)
    try:
        data = ExifTool().execute_json('-a', file_argument(path))[0]
    except Exception as e:
        raise InboxRejected('cannot be parsed: {}'.format(e)) from e
    foreign = sorted(key for key in data
                     if key != 'SourceFile' and
                     not key.startswith(IGNORED_GROUPS) and
                     key not in IMMICH_TAGS)
    if foreign:
        raise InboxRejected('holds tags Immich does not write: {}'.format(
            ', '.join(foreign[:5])))

    edit = Edit()
    descriptions = [data[k] for k in ('XMP:Description',
                                      'XMP:ImageDescription') if k in data]
    if descriptions:
        edit.description = clean_text(descriptions[0], MAX_DESCRIPTION,
                                      'the description')
    if 'XMP:DateTimeOriginal' in data:
        edit.date, edit.offset = parse_date(data['XMP:DateTimeOriginal'])
    for key, name, limit in (('XMP:GPSLatitude', 'latitude', 90),
                             ('XMP:GPSLongitude', 'longitude', 180)):
        if key in data:
            try:
                value = float(data[key])
            except (TypeError, ValueError):
                raise InboxRejected('has the {} {!r}'.format(
                    name, data[key])) from None
            if not -limit <= value <= limit:
                raise InboxRejected('has the {} {!r}'.format(name, value))
            setattr(edit, name, value)
    if (edit.latitude is None) != (edit.longitude is None):
        raise InboxRejected('has only one of latitude and longitude')
    if 'XMP:TagsList' in data:
        tags = [clean_text(t, MAX_TAG, 'a tag')
                for t in as_list(data['XMP:TagsList'])]
        if len(tags) > MAX_TAGS or any(not t.strip('/ ') for t in tags):
            raise InboxRejected('has an invalid tag list')
        edit.tags = tags
    if 'XMP:Rating' in data:
        edit.rating = data['XMP:Rating']
    if not edit.fields() and edit.rating is None:
        # i.e. not an XMP file, or one ExifTool could not read
        raise InboxRejected('holds no edit')
    return edit


def is_own_tag(tag):
    return tag.split('/')[0] in OWN_TREES


def tag_fields(tags):
    """The values of the three tag fields for a list of tag paths, like
    digiKam and Lightroom write them.

    :returns: dict of ExifTool tag -> list of values
    """
    flat = []
    for tag in tags:
        for part in tag.split('/'):
            if part and part not in flat:
                flat.append(part)
    return {
        'XMP-digiKam:TagsList': list(tags),
        'XMP-lr:HierarchicalSubject': [t.replace('/', '|') for t in tags],
        'XMP-dc:Subject': flat,
    }


def merge_tags(edit_tags, file_tags):
    """The tags to write: the ones of Immich, which are the owner's, and the
    tags of the plugin's own trees which the file has.
    """
    kept = [t for t in file_tags if is_own_tag(t)]
    own = [t for t in edit_tags if not is_own_tag(t)]
    return own + [t for t in kept if t not in own]


class Journal:
    """Records the values of a file before the inbox overwrites them, so a
    mistaken edit can be undone. One JSON object per line.
    """

    def __init__(self, path):
        self.path = path

    def record(self, file_path, before, after):
        entry = {'time': int(time.time()), 'file': file_path,
                 'before': before, 'after': after}
        with open(self.path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry, sort_keys=True) + '\n')
            f.flush()
            os.fsync(f.fileno())


#: Tags of the file which an edit can overwrite, kept in the journal.
JOURNAL_TAGS = frozenset([
    'XMP:Description', 'EXIF:ImageDescription', 'QuickTime:Description',
    'EXIF:DateTimeOriginal', 'EXIF:CreateDate', 'EXIF:OffsetTimeOriginal',
    'EXIF:OffsetTimeDigitized', 'QuickTime:CreationDate',
    'QuickTime:CreateDate', 'QuickTime:MediaCreateDate',
    'EXIF:GPSLatitude', 'EXIF:GPSLongitude', 'EXIF:GPSLatitudeRef',
    'EXIF:GPSLongitudeRef', 'XMP:GPSLatitude', 'XMP:GPSLongitude',
    'QuickTime:GPSCoordinates', 'XMP:TagsList', 'XMP:HierarchicalSubject',
    'XMP:Subject',
])

#: A position of a file differs from the sidecar by at most it, EXIF stores
#: degrees, minutes and seconds.
POSITION_EPSILON = 1e-4


def snapshot(media):
    """The values of the tags an edit can overwrite, for the journal."""
    attributes = media.get_exiftool_attributes() or {}
    return {key: value for key, value in attributes.items()
            if key in JOURNAL_TAGS}


def offset_to_write(media, edit):
    """The offset of an edit which is stored in a photo. Immich writes UTC
    when it knows no time zone, that is not an offset of the photo.
    """
    if edit.offset and edit.offset != '+00:00':
        return edit.offset
    attributes = media.get_exiftool_attributes() or {}
    if edit.offset and attributes.get('EXIF:OffsetTimeOriginal'):
        return edit.offset
    return None


def apply_edit(media, edit, journal):
    """Write the edits into a file and check them.

    :param media: The Photo or Video of the file.
    :param Edit edit:
    :param Journal journal:
    :returns: list of the fields which were written
    :raises InboxRejected: if the file cannot store them or they were not
        stored as read back
    """
    fields = edit.fields()
    if not fields:
        return []
    before = snapshot(media)
    offset = offset_to_write(media, edit) if edit.date else None
    journal.record(media.source, before, {
        'description': edit.description,
        'date': edit.date.isoformat() if edit.date else None,
        'offset': offset, 'latitude': edit.latitude,
        'longitude': edit.longitude, 'tags': edit.tags})

    tags = None
    if edit.tags is not None:
        tags = merge_tags(edit.tags, media.get_tag_paths())

    media.batch_writes()
    try:
        if edit.description is not None:
            media.set_description(edit.description)
        if edit.date is not None:
            media.set_date_taken(edit.date, offset)
        if edit.has_position():
            media.set_location(edit.latitude, edit.longitude)
        if tags is not None:
            media.set_tag_paths(tags)
    finally:
        written = media.write_batched()
    if not written:
        raise InboxUnstorable('the file cannot store {}'.format(
            ', '.join(fields)))

    problems = verify_edit(type(media)(media.source), edit, tags)
    if problems:
        raise InboxRejected('{} not stored as written'.format(
            ', '.join(problems)))
    return fields


def verify_edit(media, edit, tags):
    """Read the file again and compare. Dates to the second, positions within
    POSITION_EPSILON.

    :returns: list of the fields which differ
    """
    problems = []
    if (edit.description is not None and
            media.get_description() != edit.description):
        problems.append('description')
    if edit.date is not None:
        taken = media.get_date_taken()
        if taken is None or tuple(taken)[:6] != (
                edit.date.year, edit.date.month, edit.date.day,
                edit.date.hour, edit.date.minute, edit.date.second):
            problems.append('date')
    if edit.has_position():
        latitude = media.get_coordinate('latitude')
        longitude = media.get_coordinate('longitude')
        if (latitude is None or longitude is None or
                abs(latitude - edit.latitude) > POSITION_EPSILON or
                abs(longitude - edit.longitude) > POSITION_EPSILON):
            problems.append('position')
    if tags is not None and sorted(media.get_tag_paths()) != sorted(tags):
        problems.append('tags')
    return problems


def take_sidecar(path, owner_uid):
    """Rename a sidecar to its working name, so that an edit which Immich
    makes meanwhile starts a new one, and read it.

    :returns: tuple of the Edit and the working path, or None if there is no
        sidecar
    :raises InboxRejected: with the sidecar back under its name, unless a new
        one was written meanwhile
    """
    sidecar = sidecar_path(path)
    working = sidecar + WORKING_SUFFIX
    # A run which was interrupted left its sidecar under the working name
    give_back(working, sidecar)
    if not os.path.lexists(sidecar):
        return None
    check_sidecar(sidecar, owner_uid)
    try:
        os.rename(sidecar, working)
    except OSError as e:
        raise InboxRejected('cannot be taken: {}'.format(e)) from e
    try:
        return read_sidecar(working, owner_uid), working
    except InboxRejected:
        give_back(working, sidecar)
        raise


def backup_path(backup_dir, relative):
    """Where the copy of a sidecar is kept, for a path in the library."""
    return os.path.join(backup_dir, *relative.split('/')) + '.xmp'


def back_up(sidecar, backup_dir, relative):
    """Keep a copy of a sidecar which is the only store of its edits. Immich
    deletes the sidecar it wrote when its asset is purged, the original stays.
    """
    target = backup_path(backup_dir, relative)
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    temporary = target + '.tmp'
    with open(sidecar, 'rb') as source, open(temporary, 'wb') as copy:
        copy.write(source.read(MAX_SIDECAR_SIZE + 1))
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)


def restore(sidecar, backup_dir, relative):
    """Put a copy back where Immich deleted the sidecar. It belongs to the
    plugin's user then, Immich cannot delete it again.

    :returns: bool, True if it was restored
    """
    source = backup_path(backup_dir, relative)
    if os.path.lexists(sidecar) or not os.path.isfile(source):
        return False
    temporary = sidecar + '.restoring'
    with open(source, 'rb') as copy, open(temporary, 'wb') as target:
        target.write(copy.read(MAX_SIDECAR_SIZE + 1))
    os.chmod(temporary, 0o644)
    os.rename(temporary, sidecar)
    return True


def give_back(working, sidecar):
    """Put a sidecar which is not taken where it was. A newer sidecar of
    Immich is not replaced, the old one stays under its working name then.
    """
    if os.path.lexists(sidecar):
        return
    try:
        os.rename(working, sidecar)
    except OSError:
        pass
