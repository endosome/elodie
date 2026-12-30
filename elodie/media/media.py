"""
The media module provides a base :class:`Media` class for media objects that
are tracked by Elodie. The Media class provides some base functionality used
by all the media types, but isn't itself used to represent anything. Its
sub-classes (:class:`~elodie.media.audio.Audio`,
:class:`~elodie.media.photo.Photo`, and :class:`~elodie.media.video.Video`)
are used to represent the actual files.

.. moduleauthor:: Jaisen Mathai <jaisen@jmathai.com>
"""

import os
import re

# load modules
from elodie import dates
from elodie.external.pyexiftool import ExifTool, file_argument
from elodie.media.base import Base

class Media(Base):

    """The base class for all media objects.

    :param str source: The fully qualified path to the video file.
    """

    __name__ = 'Media'

    d_coordinates = {
        'latitude': 'latitude_ref',
        'longitude': 'longitude_ref'
    }

    def __init__(self, source=None):
        super(Media, self).__init__(source)
        self.exif_map = {
            'date_taken': [
                'EXIF:DateTimeOriginal',
                'EXIF:CreateDate',
                'EXIF:ModifyDate'
            ]
        }
        self.camera_make_keys = ['EXIF:Make', 'QuickTime:Make']
        self.camera_model_keys = ['EXIF:Model', 'QuickTime:Model']
        self.album_keys = ['XMP-xmpDM:Album', 'XMP:Album']
        self.title_key = 'XMP:Title'
        self.description_key = 'XMP:Description'
        # Written with the description, so that the programs which read only
        #  one of the tags show it. Elodie reads description_key.
        self.description_extra_keys = ['EXIF:ImageDescription']
        self.latitude_keys = ['EXIF:GPSLatitude']
        self.longitude_keys = ['EXIF:GPSLongitude']
        self.latitude_ref_key = 'EXIF:GPSLatitudeRef'
        self.longitude_ref_key = 'EXIF:GPSLongitudeRef'
        self.original_name_key = 'XMP:OriginalFileName'
        self.rating_key = 'XMP:Rating'
        self.set_gps_ref = True
        self.exif_metadata = None

    def get_album(self):
        """Get album from EXIF

        :returns: None or string
        """
        if(not self.is_valid()):
            return None

        exiftool_attributes = self.get_exiftool_attributes()
        if exiftool_attributes is None:
            return None

        for album_key in self.album_keys:
            if album_key in exiftool_attributes:
                return str(exiftool_attributes[album_key])

        return None

    def get_coordinate(self, type='latitude'):
        """Get latitude or longitude of media from EXIF

        :param str type: Type of coordinate to get. Either "latitude" or
            "longitude".
        :returns: float or None if not present in EXIF or a non-photo file
        """

        if self.batched_position is not None:
            # Set but not written yet, i.e. its time zone is the one of the
            #  date taken of a video written with it
            return self.batched_position[0 if type == 'latitude' else 1]

        exif = self.get_exiftool_attributes()
        if not exif:
            return None

        # The lat/lon _keys array has an order of precedence.
        # The first key is writable and we will give the writable
        #   key precence when reading.
        direction_multiplier = 1.0
        for key in self.latitude_keys + self.longitude_keys:
            if key not in exif:
                continue
            if isinstance(exif[key], str) and len(exif[key]) == 0:
                # If exiftool GPS output is empty, the data returned will be a str
                # with 0 length.
                # https://github.com/jmathai/elodie/issues/354
                continue

            # Cast coordinate to a float due to a bug in exiftool's
            #   -json output format.
            # https://github.com/jmathai/elodie/issues/171
            # http://u88.n24.queensu.ca/exiftool/forum/index.php/topic,7952.0.html  # noqa
            this_coordinate = float(exif[key])

            # Only EXIF stores the position without its sign, ExifTool gives
            #  XMP and Composite positions signed: a reference must not turn
            #  those around (videos read them)
            signed = not key.startswith('EXIF:')
            if type == 'latitude' and key in self.latitude_keys:
                if not signed and self.latitude_ref_key in exif and \
                        exif[self.latitude_ref_key] == 'S':
                    direction_multiplier = -1.0
                return this_coordinate * direction_multiplier
            elif type == 'longitude' and key in self.longitude_keys:
                if not signed and self.longitude_ref_key in exif and \
                        exif[self.longitude_ref_key] == 'W':
                    direction_multiplier = -1.0
                return this_coordinate * direction_multiplier

        return None

    def get_description(self):
        """Get the description for a photo or video

        :returns: str or None if no description is set or not a valid media type
        """
        if(not self.is_valid()):
            return None

        exiftool_attributes = self.get_exiftool_attributes()

        if exiftool_attributes is None:
            return None

        if(self.description_key not in exiftool_attributes):
            return None

        # ExifTool returns numbers for descriptions like "2019"
        return str(exiftool_attributes[self.description_key])

    def get_exiftool_attributes(self):
        """Get attributes for the media object from exiftool.

        :returns: dict, or None if exiftool returned nothing.
        """
        source = self.source

        #Cache exif metadata results and use if already exists for media
        if(self.exif_metadata is None):
            self.exif_metadata = ExifTool().get_metadata(source)

        if not self.exif_metadata:
            return None

        return self.exif_metadata

    def get_camera_make(self):
        """Get the camera make stored in EXIF.

        :returns: str
        """
        if(not self.is_valid()):
            return None

        exiftool_attributes = self.get_exiftool_attributes()

        if exiftool_attributes is None:
            return None

        for camera_make_key in self.camera_make_keys:
            if camera_make_key in exiftool_attributes:
                return str(exiftool_attributes[camera_make_key])

        return None

    def get_camera_model(self):
        """Get the camera make stored in EXIF.

        :returns: str
        """
        if(not self.is_valid()):
            return None

        exiftool_attributes = self.get_exiftool_attributes()

        if exiftool_attributes is None:
            return None

        for camera_model_key in self.camera_model_keys:
            if camera_model_key in exiftool_attributes:
                return str(exiftool_attributes[camera_model_key])

        return None

    def get_original_name(self):
        """Get the original name stored in EXIF.

        :returns: str
        """
        if(not self.is_valid()):
            return None

        exiftool_attributes = self.get_exiftool_attributes()

        if exiftool_attributes is None:
            return None

        if(self.original_name_key not in exiftool_attributes):
            return None

        return str(exiftool_attributes[self.original_name_key])

    def get_title(self):
        """Get the title for a photo of video

        :returns: str or None if no title is set or not a valid media type
        """
        if(not self.is_valid()):
            return None

        exiftool_attributes = self.get_exiftool_attributes()

        if exiftool_attributes is None:
            return None

        if(self.title_key not in exiftool_attributes):
            return None

        return str(exiftool_attributes[self.title_key])

    def for_copy(self, file_path):
        """A media object for a copy of this file which was not changed
        since it was copied. It has the metadata of this file, reading it
        again was an ExifTool call for each imported file.

        :param str file_path: Path of the copy.
        """
        copy = super(Media, self).for_copy(file_path)
        copy.exif_metadata = self.exif_metadata
        return copy

    def batch_writes(self):
        """Collect the tags of the setters and write them in one ExifTool
        call with write_batched(). ExifTool rewrites the whole file for each
        write, which takes long for large videos.
        """
        self.batched_tags = {}

    def write_batched(self):
        """Write the tags collected since batch_writes().

        :returns: bool, True if they were written.
        """
        tags = self.batched_tags
        self.batched_tags = None
        self.batched_position = None
        if not tags:
            return True
        status = self.__set_tags(tags)
        self.reset_cache()
        return status

    def reset_cache(self):
        """Resets any internal cache
        """
        if self.batched_tags is not None:
            # Nothing was written to the file yet
            return
        self.exiftool_attributes = None
        self.exif_metadata = None
        super(Media, self).reset_cache()

    def set_album(self, album):
        """Set album for a photo

        :param str name: Name of album
        :returns: bool
        """
        if(not self.is_valid()):
            return None

        if self.skip_write('set_album', (album,), album=album):
            return True

        tags = {self.album_keys[0]: album}
        if not album:
            # Remove the album from all keys it is read from, otherwise the
            #  value of a fallback key would become the album.
            tags = {key: '' for key in self.album_keys}
        status = self.__set_tags(tags)
        self.reset_cache()

        return status

    def set_date_taken(self, time, offset=None):
        """Set the date/time a photo was taken.

        :param datetime time: datetime object of when the photo was taken
        :param str offset: UTC offset of the time like +01:00, if it is known
        :returns: bool
        """
        if(time is None):
            return False

        if self.skip_write('set_date_taken', (time,),
                           date_taken=dates.wall_clock(time)):
            return True

        status = self.__set_tags(self.get_date_taken_tags(time, offset))
        self.reset_cache()
        return status

    #: Dates which are not written when the date taken is set: the date of
    #: the last modification is not the date taken, it is only read when no
    #: other date exists.
    date_taken_read_only_keys = ('EXIF:ModifyDate',)

    def get_date_taken_tags(self, time, offset=None):
        """Get the tags to write for a date taken. Photos store the date
        as it is, without a time zone, and its offset to UTC when it is known.

        :param datetime time: The date without a time zone.
        :param str offset: UTC offset like +01:00.
        :returns: dict
        """
        formatted_time = time.strftime('%Y:%m:%d %H:%M:%S')
        tags = {key: formatted_time for key in self.exif_map['date_taken']
                if key not in self.date_taken_read_only_keys}
        if offset:
            tags['EXIF:OffsetTimeOriginal'] = offset
            tags['EXIF:OffsetTimeDigitized'] = offset
        return tags

    def set_description(self, description):
        """Set description for a photo or video

        :param str description: Description of the photo/video
        :returns: bool
        """
        if(not self.is_valid()):
            return None

        if(description is None):
            return None

        if self.skip_write('set_description', (description,),
                           description=description):
            return True

        tags = {key: description for key in
                [self.description_key] + self.description_extra_keys}
        status = self.__set_tags(tags)
        self.reset_cache()

        return status

    def set_location(self, latitude, longitude):
        if(not self.is_valid()):
            return None

        # The lat/lon _keys array has an order of precedence.
        # The first key is writable and we will give the writable
        #   key precence when reading.
        if self.skip_write('set_location', (latitude, longitude),
                           latitude=latitude, longitude=longitude):
            return True

        tags = {
            self.latitude_keys[0]: latitude,
            self.longitude_keys[0]: longitude,
        }

        # If self.set_gps_ref == True then it means we are writing an EXIF
        #   GPS tag which requires us to set the reference key.
        # That's because the lat/lon are absolute values. Both are set, the
        #  ones of an earlier location could be of the other hemisphere.
        if self.set_gps_ref:
            tags[self.latitude_ref_key] = 'S' if latitude < 0 else 'N'
            tags[self.longitude_ref_key] = 'W' if longitude < 0 else 'E'

        tags.update(self.get_position_tags(latitude, longitude))
        if self.batched_tags is not None:
            self.batched_position = (latitude, longitude)
        status = self.__set_tags(tags)
        self.reset_cache()

        return status

    def get_position_tags(self, latitude, longitude):
        """Tags written with the position besides the first key."""
        return {}

    people_key = 'XMP:PersonInImage'
    archived_key = 'XMP:Archived'
    auto_albums_key = 'XMP:AutoAlbums'
    original_checksum_key = 'XMP:OriginalChecksum'
    stack_key = 'XMP:Stack'
    stack_primary_key = 'XMP:StackPrimary'

    def get_people(self):
        """Get the names of the people in the photo, from
        XMP-iptcExt:PersonInImage.

        :returns: list of str
        """
        if not self.is_valid():
            return []
        value = (self.get_exiftool_attributes() or {}).get(self.people_key)
        if value is None:
            return []
        return [str(v) for v in (value if isinstance(value, list) else [value])]

    def set_people(self, names):
        """Set the names of the people in the photo.

        :param list names:
        :returns: bool
        """
        if not self.is_valid():
            return None
        if self.skip_write('set_people', (tuple(names),), people=list(names)):
            return True
        status = self.__set_tags({self.people_key: list(names)})
        self.reset_cache()
        return status

    region_info_key = 'XMP-mwg-rs:RegionInfo'

    def get_region_info(self):
        """The face regions of the file (MWG RegionInfo).

        :returns: tuple of (width, height of AppliedToDimensions or None,
            list of region dicts), the list is empty if there are none
        """
        if not self.is_valid():
            return None, []
        data = ExifTool().execute_json(
            '-struct', '-XMP-mwg-rs:RegionInfo',
            file_argument(self.source))[0]
        info = data.get('XMP:RegionInfo')
        if not isinstance(info, dict):
            return None, []
        dimensions = info.get('AppliedToDimensions') or {}
        listed = info.get('RegionList') or []
        if isinstance(listed, dict):
            listed = [listed]
        size = None
        if dimensions.get('W') and dimensions.get('H'):
            size = (int(dimensions['W']), int(dimensions['H']))
        return size, listed

    def get_image_size(self):
        """The width and height of the image as it is stored.

        :returns: tuple or None
        """
        attributes = self.get_exiftool_attributes() or {}
        width = attributes.get('File:ImageWidth')
        height = attributes.get('File:ImageHeight')
        if isinstance(width, int) and isinstance(height, int):
            return width, height
        return None

    def get_orientation(self):
        """The EXIF orientation, 1 if there is none."""
        value = (self.get_exiftool_attributes() or {}).get('EXIF:Orientation')
        return value if isinstance(value, int) and 1 <= value <= 8 else 1

    def set_region_info(self, argument):
        """Set the face regions to a structure in ExifTool's syntax, an
        empty one removes them."""
        if not self.is_valid():
            return None
        if self.skip_write('set_region_info', (argument,)):
            return True
        status = self.__set_tags({self.region_info_key: argument})
        self.reset_cache()
        return status

    def set_auto_albums(self, album, marker):
        """Add the album an automatic rule chose (elodie.auto_albums) and the
        marker which says the rule ran, in one write.

        :param str album: All albums of the file, with the new one, or None
            if the file has it already.
        :param str marker: Value of XMP-elodie:AutoAlbums
        """
        if not self.is_valid():
            return None
        kwargs = {'album': album} if album else {}
        if self.skip_write('set_auto_albums', (album, marker), **kwargs):
            return True
        tags = {self.auto_albums_key: marker}
        if album:
            tags[self.album_keys[0]] = album
        status = self.__set_tags(tags)
        self.reset_cache()
        return status

    def get_archived(self):
        """Whether the photo is archived in Immich (XMP-elodie:Archived)."""
        if not self.is_valid():
            return False
        value = (self.get_exiftool_attributes() or {}).get(self.archived_key)
        return str(value).strip().lower() in ('1', 'true', 'yes')

    def set_archived(self, archived):
        """Set or remove the archived mark."""
        if not self.is_valid():
            return None
        if self.skip_write('set_archived', (archived,), archived=archived):
            return True
        status = self.__set_tags({self.archived_key: '1' if archived else ''})
        self.reset_cache()
        return status

    def get_stack(self):
        """The stack of the photo in Immich (XMP-elodie:Stack and
        XMP-elodie:StackPrimary).

        :returns: list of the key of the stack and whether the photo is the
            one shown for it, None if it is in no stack
        """
        if not self.is_valid():
            return None
        attributes = self.get_exiftool_attributes() or {}
        key = str(attributes.get(self.stack_key) or '').strip()
        if not key:
            return None
        primary = str(attributes.get(self.stack_primary_key)).strip().lower()
        return [key, primary in ('1', 'true', 'yes')]

    def set_stack(self, stack):
        """Set the stack as get_stack() returns it, None removes it."""
        if not self.is_valid():
            return None
        if self.skip_write('set_stack', (stack,), stack=stack):
            return True
        key, primary = stack if stack else ('', False)
        status = self.__set_tags({
            self.stack_key: key,
            self.stack_primary_key: '1' if primary else ''})
        self.reset_cache()
        return status

    def get_seeded_tag_paths(self):
        """The tags of the file, whichever of the three fields holds them:
        Immich reads only the first one it finds (the TagsList, else the
        hierarchy, else the flat keywords), so a TagsList written by the
        plugin must hold the others too or they disappear in Immich.

        :returns: list of paths like "Trips/Sydney", without duplicates
        """
        if not self.is_valid():
            return []
        attributes = self.get_exiftool_attributes() or {}

        def as_list(key):
            value = attributes.get(key)
            if value is None:
                return []
            return [str(v) for v in (value if isinstance(value, list) else [value])]

        paths = as_list(self.tag_list_key)
        for hierarchy in as_list('XMP:HierarchicalSubject'):
            path = hierarchy.replace('|', '/')
            if path not in paths:
                paths.append(path)
        parts = {part for path in paths for part in path.split('/')}
        for keyword in as_list('XMP:Subject'):
            if keyword not in parts and keyword not in paths:
                paths.append(keyword)
        return paths

    #: The tag lists of Immich's tags: digiKam's, which Immich reads first,
    #: Lightroom's hierarchy and the flat keywords.
    tag_list_key = 'XMP:TagsList'

    def get_tag_paths(self):
        """Get the tags of the file as paths like "Trips/Sydney", from the
        list Immich reads first.

        :returns: list of str, empty if there are none
        """
        if not self.is_valid():
            return []
        attributes = self.get_exiftool_attributes() or {}
        value = attributes.get(self.tag_list_key)
        if value is None:
            return []
        return [str(v) for v in (value if isinstance(value, list)
                                 else [value])]

    def set_tag_paths(self, tags):
        """Set the tags of the file in the three tag fields.

        :param list tags: Paths like "Trips/Sydney".
        :returns: bool
        """
        if not self.is_valid():
            return None
        flat = []
        for tag in tags:
            for part in tag.split('/'):
                if part and part not in flat:
                    flat.append(part)
        if self.skip_write('set_tag_paths', (tuple(tags),), tags=list(tags)):
            return True
        status = self.__set_tags({
            self.tag_list_key: list(tags),
            'XMP:HierarchicalSubject': [t.replace('/', '|') for t in tags],
            'XMP:Subject': flat,
        })
        self.reset_cache()
        return status

    def set_original_name(self, name=None):
        """Sets the original name EXIF tag if not already set.

        :returns: True, False, None
        """
        if(not self.is_valid()):
            return None

        # If EXIF original name tag is set then we return.
        if self.get_original_name() is not None:
            return None

        source = self.source

        if not name:
            name = os.path.basename(source)

        if self.skip_write('set_original_name', (name,),
                           original_name=name):
            return True

        tags = {self.original_name_key: name}
        status = self.__set_tags(tags)
        self.reset_cache()
        return status

    def get_original_checksum(self):
        """The sha256 of the file this one was imported from.

        :returns: str or None
        """
        if not self.is_valid():
            return None
        value = (self.get_exiftool_attributes() or {}).get(
            self.original_checksum_key)
        return str(value) if value is not None else None

    def set_original_checksum(self, checksum):
        """Set the sha256 of the file this one was imported from. gh-311"""
        if not self.is_valid():
            return None
        if self.skip_write('set_original_checksum', (checksum,)):
            return True
        status = self.__set_tags({self.original_checksum_key: checksum})
        self.reset_cache()
        return status

    def set_title(self, title):
        """Set title for a photo.

        :param str title: Title of the photo.
        :returns: bool
        """
        if(not self.is_valid()):
            return None

        if(title is None):
            return None

        if self.skip_write('set_title', (title,), title=title):
            return True

        tags = {self.title_key: title}
        status = self.__set_tags(tags)
        self.reset_cache()

        return status

    def get_rating(self):
        """Get rating from EXIF

        :returns: int or None if file invalid or no exif data
        """
        if(not self.is_valid()):
            return None

        exiftool_attributes = self.get_exiftool_attributes()
        if exiftool_attributes is None:
            return None

        if(self.rating_key not in exiftool_attributes):
            return None

        try:
            return int(exiftool_attributes[self.rating_key])
        except (ValueError, TypeError):
            return None

    def set_rating(self, rating):
        """Set rating for a photo
        
        :param rating: Rating value or empty string to remove rating
        :returns: bool
        """
        if(not self.is_valid()):
            return None

        if self.skip_write('set_rating', (rating,),
                           rating=rating if rating != '' else None):
            return True

        tags = {self.rating_key: rating}
        status = self.__set_tags(tags)
        self.reset_cache()
        return status

    def __set_tags(self, tags):
        if(not self.is_valid()):
            return None

        if self.batched_tags is not None:
            # Written by write_batched(), a later value of a tag replaces an
            #  earlier one like when they are written one after another
            self.batched_tags.update(tags)
            return True

        source = self.source
        # Files without a date in their metadata use the modification time
        #  as the date taken. We keep it so writing tags does not change it.
        stat_info = os.stat(source)
        # exiftool keeps the file before writing to it as a backup unless
        #  one exists already. We remove it only if it was created now.
        backup = source + '_original'
        backup_exists = os.path.exists(backup)

        status = ExifTool().set_tags(tags, source)

        os.utime(source, ns=(stat_info.st_atime_ns, stat_info.st_mtime_ns))
        if not backup_exists and os.path.exists(backup):
            os.remove(backup)

        return self._write_succeeded(status)

    @staticmethod
    def output_was_written(status):
        """Check the output of ExifTool for writing to a new file with -o.
        It is "copied" when all tags had their value already.

        :param bytes status: Output of ExifTool.
        :returns: bool
        """
        return (bool(status) and b'due to errors' not in status and
                re.search(rb'\b1 image files (?:created|copied|updated)',
                          status) is not None)

    @staticmethod
    def _write_succeeded(status):
        """Check the output of ExifTool for writing a file. It reports the
        number of files, i.e. "0 image files updated" and "1 files weren't
        updated due to errors" for formats it cannot write like MKV.

        :param bytes status: Output of ExifTool.
        :returns: bool
        """
        if not status or b"updated due to errors" in status:
            return False
        counts = re.findall(
            rb'(\d+) image files (?:updated|unchanged)', status)
        return any(int(count) > 0 for count in counts)
