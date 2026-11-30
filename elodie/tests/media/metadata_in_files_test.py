# What the setters store, as the plan for all photo metadata in the files
# lists it: both description tags, the position in the tags players read
# (with its hemispheres), the UTC offset, and no overwritten ModifyDate.
import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))))
sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))

import datetime

import helper
from elodie import dates
from elodie.external.pyexiftool import ExifTool
from elodie.media.photo import Photo
from elodie.media.video import Video


def copy(tmp_path, name):
    path = str(tmp_path / name)
    shutil.copyfile(helper.get_file(name), path)
    return path


def read(path, *tags):
    # The ExifTool of Elodie names tags with their family 0 group, i.e.
    #  "EXIF:ImageDescription", and returns numbers
    return ExifTool().execute_json('-a', path)[0]


@pytest.mark.parametrize('name,keys', [
    ('plain.jpg', ['EXIF:ImageDescription', 'XMP:Description']),
    ('video.mov', ['QuickTime:Description', 'XMP:Description']),
])
def test_description_is_stored_in_both_places(tmp_path, name, keys):
    path = copy(tmp_path, name)
    cls = Photo if name.endswith('.jpg') else Video
    assert cls(path).set_description('Café\nline two')
    data = read(path)
    assert [data[k] for k in keys] == ['Café\nline two'] * 2
    assert cls(path).get_description() == 'Café\nline two'


@pytest.mark.parametrize('latitude,longitude,lat_ref,lon_ref', [
    (48.8566, 2.3522, 'N', 'E'),
    (-33.8688, 151.2093, 'S', 'E'),
    (40.7128, -74.006, 'N', 'W'),
    (-34.6037, -58.3816, 'S', 'W'),
])
def test_position_of_photos_and_videos_in_all_hemispheres(tmp_path, latitude, longitude, lat_ref, lon_ref):
    photo = copy(tmp_path, 'plain.jpg')
    assert Photo(photo).set_location(latitude, longitude)
    data = read(photo)
    assert (data['EXIF:GPSLatitudeRef'], data['EXIF:GPSLongitudeRef']) == (lat_ref, lon_ref)
    assert abs(data['EXIF:GPSLatitude']) == pytest.approx(abs(latitude), abs=1e-4)
    assert Photo(photo).get_coordinate('latitude') == pytest.approx(latitude, abs=1e-4)
    assert Photo(photo).get_coordinate('longitude') == pytest.approx(longitude, abs=1e-4)

    video = copy(tmp_path, 'video.mov')
    assert Video(video).set_location(latitude, longitude)
    data = read(video)
    assert data['QuickTime:GPSCoordinates'] == '%s %s' % (latitude, longitude)
    assert data['XMP:GPSLatitude'] == pytest.approx(latitude)
    assert Video(video).get_coordinate('latitude') == pytest.approx(latitude, abs=1e-4)
    assert Video(video).get_coordinate('longitude') == pytest.approx(longitude, abs=1e-4)


def test_date_of_a_photo_keeps_modify_date_and_stores_the_offset(tmp_path):
    path = copy(tmp_path, 'plain.jpg')
    ExifTool().set_tags({'EXIF:ModifyDate': '2001:02:03 04:05:06'}, path)
    assert Photo(path).set_date_taken(datetime.datetime(2025, 1, 2, 8, 15, 0), '+01:00')
    data = read(path)
    assert data['EXIF:DateTimeOriginal'] == '2025:01:02 08:15:00'
    assert data['EXIF:CreateDate'] == '2025:01:02 08:15:00'
    assert data['EXIF:ModifyDate'] == '2001:02:03 04:05:06'
    assert data['EXIF:OffsetTimeOriginal'] == data['EXIF:OffsetTimeDigitized'] == '+01:00'


def test_date_of_a_video_uses_the_given_offset(tmp_path):
    path = copy(tmp_path, 'video.mov')
    assert Video(path).set_date_taken(datetime.datetime(2025, 7, 2, 8, 15, 0), '+02:00')
    data = read(path)
    assert data['QuickTime:CreationDate'] == '2025:07:02 08:15:00+02:00'
    assert data['QuickTime:CreateDate'] == data['QuickTime:MediaCreateDate'] == '2025:07:02 06:15:00'
    assert tuple(Video(path).get_date_taken())[:6] == (2025, 7, 2, 8, 15, 0)


@pytest.mark.parametrize('value,delta', [
    ('+01:00', 3600), ('-0330', -12600), ('Z', 0), ('+05:45', 20700),
])
def test_parse_offset(value, delta):
    assert dates.parse_offset(value).total_seconds() == delta


@pytest.mark.parametrize('value', ['', None, '+1:00', '+15:00', '01:00', 'CET'])
def test_parse_offset_refuses_other_values(value):
    with pytest.raises(ValueError):
        dates.parse_offset(value)


@pytest.mark.parametrize('name', ['plain.jpg', 'video.mov'])
def test_people_and_the_archived_mark_round_trip(tmp_path, name):
    path = copy(tmp_path, name)
    cls = Photo if name.endswith('.jpg') else Video
    names = ['Ann Kowalska', 'Zażółć & <Co>', 'Bob']
    assert cls(path).set_people(names)
    assert cls(path).get_people() == names
    assert cls(path).get_archived() is False
    assert cls(path).set_archived(True)
    assert cls(path).get_archived() is True
    assert cls(path).set_archived(False)
    assert cls(path).get_archived() is False
    assert cls(path).set_people([])
    assert cls(path).get_people() == []


def test_seeded_tags_keep_what_immich_would_stop_reading(tmp_path):
    # Immich reads the TagsList, else the hierarchy, else the flat keywords:
    #  after the plugin writes a TagsList the others must be in it
    path = copy(tmp_path, 'plain.jpg')
    ExifTool().set_tags({'XMP:HierarchicalSubject': ['Trip|Sydney'],
                         'XMP:Subject': ['Trip', 'Sydney', 'Solo']}, path)
    assert Photo(path).get_tag_paths() == []
    assert Photo(path).get_seeded_tag_paths() == ['Trip/Sydney', 'Solo']
