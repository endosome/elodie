# -*- coding: utf-8
# Project imports
import calendar
import os
import sys

import shutil
import time
import datetime

import unittest.mock as mock
import pytest

sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))))
sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))

import helper
from elodie.media.media import Media
from elodie.media.video import Video
from elodie.external.pyexiftool import ExifTool


def test_video_extensions():
    video = Video()
    extensions = video.extensions

    assert 'avi' in extensions
    assert 'm4v' in extensions
    assert 'mov' in extensions
    assert 'm4v' in extensions
    assert '3gp' in extensions
    assert 'mkv' in extensions
    assert 'webm' in extensions

    valid_extensions = Video.get_valid_extensions()

    assert extensions == valid_extensions, valid_extensions

def test_empty_album():
    video = Video(helper.get_file('video.mov'))
    assert video.get_album() is None

def test_get_camera_make():
    video = Video(helper.get_file('video.mov'))
    print(video.get_metadata())
    make = video.get_camera_make()

    assert make == 'Apple', make

def test_get_camera_model():
    video = Video(helper.get_file('video.mov'))
    model = video.get_camera_model()

    assert model == 'iPhone 5', model

def test_get_coordinate():
    video = Video(helper.get_file('video.mov'))
    coordinate = video.get_coordinate()

    assert coordinate == 38.1893, coordinate

def test_get_coordinate_latitude():
    video = Video(helper.get_file('video.mov'))
    coordinate = video.get_coordinate('latitude')

    assert coordinate == 38.1893, coordinate

def test_get_coordinate_longitude():
    video = Video(helper.get_file('video.mov'))
    coordinate = video.get_coordinate('longitude')

    assert coordinate == -119.9558, coordinate

@pytest.mark.parametrize('tags,latitude,longitude', [
    # ExifTool gives XMP and Composite positions signed: an EXIF reference
    #  next to them must not turn them around
    ({'XMP:GPSLatitude': -33.8688, 'XMP:GPSLongitude': -58.3816,
      'EXIF:GPSLatitudeRef': 'S', 'EXIF:GPSLongitudeRef': 'W'}, -33.8688, -58.3816),
    ({'Composite:GPSLatitude': -33.8688, 'Composite:GPSLongitude': 151.2093,
      'EXIF:GPSLatitudeRef': 'S', 'EXIF:GPSLongitudeRef': 'E'}, -33.8688, 151.2093),
    ({'XMP:GPSLatitude': 48.8566, 'XMP:GPSLongitude': 2.3522,
      'EXIF:GPSLatitudeRef': 'N', 'EXIF:GPSLongitudeRef': 'E'}, 48.8566, 2.3522),
])
def test_get_coordinate_is_not_turned_around_by_an_exif_reference(tags, latitude, longitude):
    video = Video(helper.get_file('video.mov'))
    with mock.patch.object(video, 'get_exiftool_attributes', return_value=tags):
        assert video.get_coordinate('latitude') == latitude
        assert video.get_coordinate('longitude') == longitude

def test_get_date_taken():
    video = Video(helper.get_file('video.mov'))
    date_taken = video.get_date_taken()

    assert date_taken == (2015, 1, 19, 12, 45, 11, 0, 19, 0), date_taken

def test_get_exiftool_attributes():
    video = Video(helper.get_file('video.mov'))
    exif = video.get_exiftool_attributes()

    assert exif is not None, exif
    assert exif is not False, exif

def test_is_valid():
    video = Video(helper.get_file('video.mov'))

    assert video.is_valid()

def test_is_not_valid():
    video = Video(helper.get_file('text.txt'))

    assert not video.is_valid()

def test_set_album():
    temporary_folder, folder = helper.create_working_folder()

    origin = '%s/video.mov' % folder
    shutil.copyfile(helper.get_file('video.mov'), origin)

    video = Video(origin)
    metadata = video.get_metadata()

    assert metadata['album'] is None, metadata['album']

    status = video.set_album('Test Album')

    assert status == True, status

    video_new = Video(origin)
    metadata_new = video_new.get_metadata()

    shutil.rmtree(folder)

    assert metadata_new['album'] == 'Test Album', metadata_new['album']

def test_set_date_taken():
    temporary_folder, folder = helper.create_working_folder()

    origin = '%s/video.mov' % folder
    shutil.copyfile(helper.get_file('video.mov'), origin)

    video = Video(origin)
    status = video.set_date_taken(datetime.datetime(2013, 9, 30, 7, 6, 5))

    assert status == True, status

    video_new = Video(origin)
    metadata = video_new.get_metadata()

    date_taken = metadata['date_taken']

    shutil.rmtree(folder)

    assert date_taken == (2013, 9, 30, 7, 6, 5, 0, 273, 0), metadata['date_taken']

@pytest.mark.skipif(helper.is_windows(), reason='time.mktime does not support dates before 1970 on Windows')
def test_set_date_taken_before_1970(monkeypatch):
    monkeypatch.setattr(time, 'localtime', helper.windows_localtime)
    monkeypatch.setattr(time, 'mktime', helper.windows_mktime)
    temporary_folder, folder = helper.create_working_folder()

    origin = '%s/video.mov' % folder
    shutil.copyfile(helper.get_file('video.mov'), origin)

    video = Video(origin)
    status = video.set_date_taken(datetime.datetime(1960, 1, 1, 12, 0, 0))

    assert status == True, status

    video_new = Video(origin)
    date_taken = video_new.get_date_taken()

    shutil.rmtree(folder)

    assert date_taken == (1960, 1, 1, 12, 0, 0, 4, 1, 0), date_taken

def test_set_location():
    temporary_folder, folder = helper.create_working_folder()

    origin = '%s/video.mov' % folder
    shutil.copyfile(helper.get_file('video.mov'), origin)

    video = Video(origin)
    origin_metadata = video.get_metadata()

    # Verify that original video has different location info that what we
    #   will be setting and checking
    assert not helper.isclose(origin_metadata['latitude'], 11.1111111111), origin_metadata['latitude']
    assert not helper.isclose(origin_metadata['longitude'], 99.9999999999), origin_metadata['longitude']

    status = video.set_location(11.1111111111, 99.9999999999)

    assert status == True, status

    video_new = Video(origin)
    metadata = video_new.get_metadata()

    shutil.rmtree(folder)

    assert helper.isclose(metadata['latitude'], 11.1111111111), metadata['latitude']
    assert helper.isclose(metadata['longitude'], 99.9999999999), metadata['longitude']

def test_set_title():
    temporary_folder, folder = helper.create_working_folder()

    origin = '%s/video.mov' % folder
    shutil.copyfile(helper.get_file('video.mov'), origin)

    video = Video(origin)
    origin_metadata = video.get_metadata()

    status = video.set_title('my video title')

    assert status == True, status

    video_new = Video(origin)
    metadata = video_new.get_metadata()

    shutil.rmtree(folder)

    assert metadata['title'] == 'my video title', metadata['title']

def test_set_title_non_ascii():
    temporary_folder, folder = helper.create_working_folder()

    origin = '%s/video.mov' % folder
    shutil.copyfile(helper.get_file('video.mov'), origin)

    video = Video(origin)
    origin_metadata = video.get_metadata()

    unicode_title = u'形声字 / 形聲字' 
    status = video.set_title(unicode_title)

    assert status == True, status

    video_new = Video(origin)
    metadata = video_new.get_metadata()

    shutil.rmtree(folder)

    assert metadata['title'] == unicode_title, metadata['title']

# gh-457: mkv and webm store the date as Matroska:DateTimeOriginal
@pytest.mark.parametrize('file_name', ['video.mkv', 'video.webm'])
def test_get_date_taken_matroska(file_name):
    video = Video(helper.get_file(file_name))
    date_taken = video.get_date_taken()

    assert video.is_valid()
    # 12:00 UTC (2019:07:04 12:00:00Z) in the time zone of the computer
    assert date_taken[:6] == time.localtime(calendar.timegm((2019, 7, 4, 12, 0, 0)))[:6], date_taken

def _video_with_tags(folder, *tags):
    origin = os.path.join(folder, 'video.mov')
    shutil.copyfile(helper.get_file('video.mov'), origin)
    ExifTool().execute(b'-overwrite_original', *[t.encode() for t in tags] + [origin.encode()])
    return origin

# gh-378, gh-474: an iPhone stores the local time with its offset in
#  QuickTime:CreationDate and the UTC time in QuickTime:CreateDate. East of
#  UTC the UTC time is earlier and was used, so the video of a Live Photo got
#  a different date than its photo.
def test_get_date_taken_prefers_creation_date_over_earlier_utc_date():
    folder = helper.create_working_folder()[1]
    origin = _video_with_tags(
        folder,
        '-QuickTime:CreationDate=2021:05:01 12:00:00+02:00',
        '-QuickTime:CreateDate=2021:05:01 10:00:00',
        '-QuickTime:MediaCreateDate=2021:05:01 10:00:00',
    )

    date_taken = Video(origin).get_date_taken()

    shutil.rmtree(folder)

    assert date_taken == helper.time_convert((2021, 5, 1, 12, 0, 0, 5, 121, 0)), date_taken

def test_get_date_taken_skips_unset_date():
    folder = helper.create_working_folder()[1]
    origin = _video_with_tags(
        folder,
        '-QuickTime:CreationDate=',
        '-QuickTime:CreateDate=0000:00:00 00:00:00',
        '-QuickTime:MediaCreateDate=2021:05:01 10:00:00',
    )

    date_taken = Video(origin).get_date_taken()

    shutil.rmtree(folder)

    # MediaCreateDate is UTC, the video was taken in California (its GPS
    #  position) where it was 03:00
    assert date_taken[:6] == (2021, 5, 1, 3, 0, 0), date_taken

def test_get_date_taken_prefers_metadata_over_older_file_time():
    folder = helper.create_working_folder()[1]
    origin = os.path.join(folder, 'video.mov')
    shutil.copyfile(helper.get_file('video.mov'), origin)
    os.utime(origin, (946684800, 946684800))  # 2000-01-01

    date_taken = Video(origin).get_date_taken()

    shutil.rmtree(folder)

    assert date_taken == (2015, 1, 19, 12, 45, 11, 0, 19, 0), date_taken

def test_get_date_taken_without_metadata_uses_file_time():
    folder = helper.create_working_folder()[1]
    origin = _video_with_tags(folder, '-time:all=')
    os.utime(origin, (946684800, 946684800))  # 2000-01-01

    date_taken = Video(origin).get_date_taken()

    shutil.rmtree(folder)

    assert date_taken == time.localtime(946684800), date_taken

@pytest.mark.parametrize('value,expected', [
    ('2019-07-04', '2019:07:04 00:00:00'),
    ('2019:07:04', '2019:07:04 00:00:00'),
    ('2019-07-04T12:30:15', '2019:07:04 12:30:15'),
    ('2019-07-04T12:30', '2019:07:04 12:30:00'),
    ('2019-07-04 12:30:15+02:00', '2019:07:04 12:30:15+02:00'),
    ('2019:07:04 12:00:00Z', '2019:07:04 12:00:00Z'),
    ('2015:01:19 12:45:11-08:00', '2015:01:19 12:45:11-08:00'),
    ('2019', '2019'),
    ('', ''),
])
def test_normalize_date_string(value, expected):
    assert Video().normalize_date_string(value) == expected

def _write(path, content):
    with open(path, 'wb') as f:
        f.write(content)
    return path

@pytest.mark.parametrize('content', [
    b'',
    b'not a video',
    bytes(range(256)) * 8,
    'apple double',
], ids=['empty', 'text', 'random', 'apple-double'])
def test_is_valid_checks_the_content(tmp_path, content):
    # Only the extension was checked, the AppleDouble file ._IMG_1234.MOV of
    #  macOS or an empty file was imported as a video
    if content == 'apple double':
        path = helper.create_apple_double(str(tmp_path / 'IMG_1234.MOV'))
    else:
        path = _write(str(tmp_path / 'IMG_1234.MOV'), content)

    assert not Video(path).is_valid()

@pytest.mark.parametrize('file_name', ['video.mov', 'video.mkv', 'video.webm'])
def test_is_valid_videos(file_name):
    assert Video(helper.get_file(file_name)).is_valid()

@pytest.mark.parametrize('file_name', ['audio.m4a', 'audio.mp3', 'audio.flac', 'audio.ogg', 'audio.opus'])
def test_is_valid_audio(file_name):
    # audio.m4a, a voice memo of an iPhone, is video/quicktime
    from elodie.media.audio import Audio
    assert Audio(helper.get_file(file_name)).is_valid()
