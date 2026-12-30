"""Folders of files without a location and by extension. gh-245 gh-397 gh-271"""
import os
import time

import unittest.mock as mock

import pytest

from elodie.filesystem import FileSystem

SUNNYVALE = {'default': 'Sunnyvale', 'city': 'Sunnyvale', 'state': 'California', 'country': 'United States'}


def _folder(full_path, position=None, place=None, album=None, **directory):
    config = {'Directory': dict({'year': '%Y', 'month': '%m', 'location': '%city', 'city': '%city',
                                  'state': '%state', 'country': '%country', 'full_path': full_path}, **directory)}
    metadata = {
        'date_taken': time.strptime('2015-12-05', '%Y-%m-%d'), 'album': album, 'camera_make': None, 'extension': 'heic',
        'camera_model': None, 'latitude': position and position[0], 'longitude': position and position[1]}
    with mock.patch('elodie.filesystem.load_config', return_value=config), \
            mock.patch('elodie.filesystem.geolocation.place_name', side_effect=lambda lat, lon: (
                place if lat is not None and place else {'default': 'Unknown Location'})):
        return FileSystem().get_folder_path(metadata).replace(os.sep, '/')


@pytest.mark.parametrize('full_path, known, unknown', [
    # Without a fallback it stays like it was
    ('%year/%location', '2015/Sunnyvale', '2015/Unknown Location'),
    ('%year/%month - %location', '2015/12 - Sunnyvale', '2015/12 - Unknown Location'),
    ('%year/%location|%album', '2015/Sunnyvale', '2015/Unknown Location'),
    ('%year/%album|%location|"Unknown Location"', '2015/Sunnyvale', '2015/Unknown Location'),
    # The example of the Readme and the ones of the issues
    ('%month/%year/%album|%location|%"Beats me"', '12/2015/Sunnyvale', '12/2015/Beats me'),
    ('%year/%country|%month/%city|%state|"."', '2015/United States/Sunnyvale', '2015/12'),
    ('%year/%month/%album|%location|"."', '2015/12/Sunnyvale', '2015/12'),
    ('%year/%month/%location|""', '2015/12/Sunnyvale', '2015/12'),
    # Combined with other placeholders
    ('%year/%country - %city|%month', '2015/United States - Sunnyvale', '2015/12'),
    ('%year/%album - %month|%location', '2015/Sunnyvale', '2015/Unknown Location'),
    ('%year/%month - %city|%month', '2015/12 - Sunnyvale', '2015/12'),
])
def test_fallback_of_an_unknown_location(full_path, known, unknown):
    assert _folder(full_path, (37.37, -122.03), SUNNYVALE) == known
    assert _folder(full_path) == unknown
    # It has a location but it was not found
    assert _folder(full_path, (0.0, 0.0)) == unknown


def test_fallback_of_a_custom_folder():
    for position, expected in ((None, '2015/12'), ((37.37, -122.03), '2015/at Sunnyvale')):
        assert _folder('%year/%custom|%month', position, SUNNYVALE, custom='at %city') == expected


def test_a_location_without_a_city_is_known():
    place = {'default': 'Iceland', 'country': 'Iceland'}
    assert _folder('%year/%city|%month', (64.9, -18.0), place) == '2015/Iceland'


def test_the_album_is_a_fallback():
    assert _folder('%year/%location|%album', album='Trip') == '2015/Trip'


@pytest.mark.parametrize('full_path, expected', [
    ('%year/%extension', '2015/heic'), ('%year/%month - %extension', '2015/12 - heic'),
    ('%album|%extension', 'heic'), ('%year/%custom', '2015/heic files')])
def test_extension(full_path, expected):
    # gh-271
    assert _folder(full_path, custom='%extension files') == expected


@pytest.mark.parametrize('full_path', ['%year/%album|%location|"Unknown Location"', '%year/%country|%month/%city|"."'])
def test_a_place_which_is_not_found_is_looked_up_once_per_file(tmp_path, full_path):
    # Requests to MapQuest cost money
    from elodie import geolocation
    config = {'Directory': {'year': '%Y', 'month': '%m', 'location': '%city', 'city': '%city', 'country': '%country',
                            'full_path': full_path},
              'File': {'date': '%Y', 'location': '%city', 'name': '%date-%location.%extension'}}
    filesystem = FileSystem()
    with mock.patch('elodie.filesystem.load_config', return_value=config), \
            mock.patch.object(geolocation, 'get_key', return_value='key'), \
            mock.patch.object(geolocation, 'lookup', return_value=None) as lookup:
        for count in (1, 2):
            metadata = {'date_taken': time.strptime('2015', '%Y'), 'album': None, 'extension': 'jpg',
                        'latitude': 1.5, 'longitude': 2.5}
            filesystem.get_folder_path(metadata)
            assert filesystem.get_file_name(metadata) == '2015-unknown location.jpg'
            assert lookup.call_count == count
        # i.e. update --location
        metadata['latitude'] = 3.5
        filesystem.get_folder_path(metadata)
        assert lookup.call_count == 3
