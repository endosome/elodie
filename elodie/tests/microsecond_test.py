"""%f in the date of file names and folders. gh-363"""
import shutil
import time

import unittest.mock as mock

import pytest

import helper
from elodie.external.pyexiftool import ExifTool
from elodie.filesystem import FileSystem
from elodie.media.audio import Audio
from elodie.media.photo import Photo
from elodie.media.text import Text


@pytest.mark.parametrize('tags, expected', [
    ({'SubSecTimeOriginal': '84'}, 840000),
    ({'SubSecTimeOriginal': '5'}, 500000),
    ({'SubSecTimeOriginal': '017'}, 17000),
    ({'SubSecTimeOriginal': '1234567'}, 123456),
    ({}, 0),
    # Not the one of another date
    ({'SubSecTimeDigitized': '84', 'SubSecTime': '33'}, 0),
    ({'DateTimeOriginal': '', 'SubSecTimeOriginal': '11', 'SubSecTimeDigitized': '84'}, 840000),
])
def test_microsecond(tmp_path, tags, expected):
    path = shutil.copy(helper.get_file('plain.jpg'), str(tmp_path))
    values = {'SubSecTimeOriginal': '', 'SubSecTimeDigitized': '', 'SubSecTime': ''}
    values.update({'DateTimeOriginal': '2015:12:05 00:59:26', 'CreateDate': '2015:12:05 00:59:26'})
    values.update(tags)
    ExifTool().set_tags({'EXIF:' + key: value for key, value in values.items()}, path)

    assert Photo(path).get_metadata()['microsecond'] == expected


@pytest.mark.parametrize('value', ['x1', '', ' ', '-5', 1.5, None])
def test_a_wrong_value_is_none(value):
    # ExifTool does not write them but a camera could
    photo = Photo(helper.get_file('plain.jpg'))
    photo.get_exiftool_attributes()['EXIF:SubSecTimeOriginal'] = value
    assert photo.get_microsecond() == 0


@pytest.mark.parametrize('media', [Audio, Text])
def test_other_files_have_none(media):
    name = {Audio: 'audio.m4a', Text: 'valid.txt'}[media]
    assert media(helper.get_file(name)).get_metadata()['microsecond'] == 0


@pytest.mark.parametrize('mask, expected', [
    ('%Y-%f', '2015-017000'), ('%f', '017000'), ('%%f-%Y', '%f-2015'), ('%%%f', '%017000')])
def test_format(mask, expected):
    metadata = {'date_taken': time.strptime('2015', '%Y'), 'microsecond': 17000}
    assert FileSystem().format_date(mask, metadata) == expected


def test_file_name_and_folder(tmp_path):
    path = shutil.copy(helper.get_file('plain.jpg'), str(tmp_path))
    ExifTool().set_tags({'EXIF:SubSecTimeOriginal': '017'}, path)
    config = {'File': {'date': '%H%M%S.%f', 'name': '%date-%original_name.%extension'},
              'Directory': {'date': '%Y_%f', 'full_path': '%date'}}
    metadata = Photo(path).get_metadata()
    with mock.patch('elodie.filesystem.load_config', return_value=config):
        assert FileSystem().get_file_name(metadata) == '005926.017000-plain.jpg'
        assert FileSystem().get_folder_path(metadata) == '2015_017000'
