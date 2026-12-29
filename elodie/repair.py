"""
Repair a photo which ExifTool refuses to write to since its container is
damaged while its picture is not, i.e. a WebP with a stray byte at its end.

Only a repair which provably loses nothing is made: the repaired file is the
original without the few bytes after the end of its container, every other
byte is the same. The bytes which are removed are reported. Nothing is
guessed: a truncated file, or one damaged in another way, stays as it is.

A format gets a repair by a function in REPAIRS, which finds the end of the
container.
"""
import os
import struct
import tempfile

from shutil import copymode

from elodie.external.pyexiftool import ExifTool

#: Formats ExifTool reads but cannot write, there is nothing to repair.
UNWRITABLE_EXTENSIONS = ('avi', 'mkv', 'mpeg', 'mpg', 'mts', 'webm')

#: More bytes than this after the end may be data, i.e. of another program
MAX_TAIL = 64

#: Larger files are not read, no picture in a format below comes near it
MAX_SIZE = 512 * 1024 * 1024


def is_unwritable(path):
    return os.path.splitext(path)[1][1:].lower() in UNWRITABLE_EXTENSIONS


def webp_end(content):
    """The end of a WebP according to its header.

    :returns: int, None if it is not a WebP or its chunks do not end exactly
        there, i.e. when it is truncated
    """
    if content[:4] != b'RIFF' or content[8:12] != b'WEBP':
        return None
    end = struct.unpack('<I', content[4:8])[0] + 8
    if end > len(content):
        return None
    position = 12
    has_picture = False
    while position + 8 <= end:
        has_picture = has_picture or content[position:position + 4] in (b'VP8 ', b'VP8L', b'ANMF')
        size = struct.unpack('<I', content[position + 4:position + 8])[0]
        position += 8 + size + size % 2
    return end if position == end and has_picture else None


REPAIRS = (webp_end,)


def _can_be_written(path):
    """Write a tag to a file and read it back. It changes the file."""
    exiftool = ExifTool()
    status = exiftool.execute(b'-overwrite_original', b'-XMP-xmpDM:Album=elodie', os.fsencode(path))
    return b'1 image files updated' in status and exiftool.get_tag('XMP:Album', path) == 'elodie'


def repair(path, apply_changes=True):
    """Repair a file in place. Its modification time and mode stay.

    :param bool apply_changes: False only tells if it can be repaired
    :returns: bytes which were removed from its end, None if it was not
        changed since there is no safe repair
    """
    if os.path.getsize(path) > MAX_SIZE:
        return None
    with open(path, 'rb') as handle:
        content = handle.read(12)
        if content[:4] != b'RIFF' or content[8:] != b'WEBP':
            # The only format with a repair, others are not read into memory
            return None
        content += handle.read()
    for find_end in REPAIRS:
        end = find_end(content)
        if end is not None and 0 < len(content) - end <= MAX_TAIL:
            break
    else:
        return None

    directory, name = os.path.split(os.path.abspath(path))
    # The name does not end with the extension of a photo, nothing imports it
    with tempfile.TemporaryDirectory(prefix='elodie-repair-') as folder:
        trial = os.path.join(folder, 'trial' + os.path.splitext(name)[1])
        with open(trial, 'wb') as handle:
            handle.write(content[:end])
        if not _can_be_written(trial):
            return None
    if not apply_changes:
        return content[end:]

    stat = os.stat(path)
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix='.%s.' % name, suffix='.elodie-tmp')
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(content[:end])
            handle.flush()
            os.fsync(handle.fileno())
        copymode(path, temporary)
        os.utime(temporary, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.remove(temporary)
        raise
    return content[end:]
