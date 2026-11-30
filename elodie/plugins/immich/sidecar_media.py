"""
The metadata of files ExifTool cannot write (MKV, WebM, AVI, MPG, MPEG, MTS)
in ``<file>.xmp``, the sidecar Immich reads and writes too. For these files
the sidecar is the permanent store: Elodie's tags (albums, rating, people,
tags, archived) go into it like into the file of any other format.

An existing sidecar of Immich holds its edits (description, position, date,
tags). The plugin cannot rewrite a file of another user in a sticky folder, but
it can replace it as the owner of the folder: the content is copied, changed
and put in place, so the edits stay and the sidecar becomes the plugin's. Immich
cannot write to it after that, an edit made in Immich for such a file is not
kept (and its failed write is in Immich's log).
"""
import os
import shutil

from elodie.media.photo import Photo

#: Formats ExifTool reads but cannot write.
UNWRITABLE_EXTENSIONS = ('avi', 'mkv', 'mpeg', 'mpg', 'mts', 'webm')


def is_unwritable(path):
    return os.path.splitext(path)[1][1:].lower() in UNWRITABLE_EXTENSIONS


def sidecar_of(path):
    return path + '.xmp'


class SidecarMedia(Photo):
    """The sidecar of a file as a media object: its XMP tags are read and
    written with the setters of Elodie."""

    extensions = ('xmp',)
    #: Keeps it out of the file types Elodie imports and organizes
    not_a_file_type = True

    def is_valid(self):
        return bool(self.source) and self.source.lower().endswith('.xmp')

    def get_exiftool_attributes(self):
        if not os.path.exists(self.source):
            return {}
        return super(SidecarMedia, self).get_exiftool_attributes()

    def get_date_taken(self):
        # A file without a sidecar has an empty state; the date of a file
        #  comes from the file itself, never from here
        if not os.path.exists(self.source):
            return None
        return super(SidecarMedia, self).get_date_taken()

    def get_region_info(self):
        if not os.path.exists(self.source):
            return None, []
        return super(SidecarMedia, self).get_region_info()


def open_for_writing(path):
    """The sidecar media object of a file, its sidecar made the plugin's own
    (and created if there is none).

    :returns: SidecarMedia
    """
    sidecar = sidecar_of(path)
    if os.path.lexists(sidecar):
        if os.path.islink(sidecar) or not os.path.isfile(sidecar):
            raise OSError('{} is not a regular file'.format(sidecar))
        if os.stat(sidecar).st_uid != os.getuid():
            copy = sidecar + '.elodie-copy'
            shutil.copyfile(sidecar, copy)
            os.chmod(copy, 0o644)
            os.replace(copy, sidecar)
    else:
        with open(sidecar, 'w'):
            pass
        os.chmod(sidecar, 0o644)
    return SidecarMedia(sidecar)


def open_for_reading(path):
    return SidecarMedia(sidecar_of(path))
