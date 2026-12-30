"""Any metadata must result in a path inside of the library which the file system allows. The seeds are fixed, a failure
can be repeated."""
import os
import random
import time

import unittest.mock as mock

import pytest

from elodie.filesystem import FileSystem

PIECES = ['..', '.', '/', '\\', ' ', '-', '%title', '%f', '%', '"', '|', '\n', '\r', '\0', '\x7f', '\t', '\\1', 'a', 'Ab', '1', '(', ')',
          '山' * 90, 'x' * 260, 'é', '\udce9', '🎄', '{', '}', '$', '-1', '.jpg', '~', 'CON', ':', '*']
FOLDERS = ['%date/%album|%location|"Unknown Location"', '%year/%country|%month/%city|"."', '%album', '%camera_make %camera_model/%custom',
           '%year-%month/%album - %city|%extension', '%"x"/%location|""']
NAMES = ['%date-%original_name-%title.%extension', '%title%album.%extension', '%original_name', '%date %location (%title).%extension']


def _text(chosen):
    return chosen.choice([None, '', ''.join(chosen.choice(PIECES) for _ in range(chosen.randint(1, 6)))])


@pytest.mark.parametrize('seed', range(8))
def test_paths(tmp_path, seed):
    chosen = random.Random(seed)
    library = str(tmp_path / 'library')
    for _ in range(250):
        config = {
            'Directory': {'date': '%Y-%m', 'year': '%Y', 'month': '%m', 'location': '%city, %state', 'city': '%city',
                          'country': '%country', 'custom': '%album %location', 'full_path': chosen.choice(FOLDERS)},
            'File': {'date': '%Y-%m-%d_%H-%M-%S', 'location': '%city', 'name': chosen.choice(NAMES),
                     'capitalization': chosen.choice(['upper', 'lower', 'keep'])}}
        metadata = {key: _text(chosen) for key in ('album', 'title', 'camera_make', 'camera_model', 'original_name')}
        metadata.update({
            'date_taken': time.gmtime(chosen.randint(0, 2 ** 31)), 'microsecond': chosen.randint(0, 999999),
            'base_name': _text(chosen) or 'x', 'extension': 'jpg', 'latitude': 1.0, 'longitude': 1.0})
        place = {key: value for key, value in (('city', _text(chosen)), ('state', _text(chosen)), ('country', _text(chosen))) if value}
        place['default'] = place.get('city') or 'Unknown Location'
        filesystem = FileSystem()
        with mock.patch('elodie.filesystem.load_config', return_value=config), \
                mock.patch('elodie.filesystem.geolocation.place_name', return_value=place):
            path = filesystem.get_destination_path(__file__, library, metadata)
            again = FileSystem().get_destination_path(__file__, library, metadata)
        context = (config, metadata, place, path)
        assert path == again, context
        assert path is None or path.startswith(library + os.sep), context
        for part in (path or '')[len(library) + 1:].split(os.sep):
            assert len(os.fsencode(part)) <= 255, context
            assert not any(ord(character) < 32 or ord(character) == 127 for character in part), context
        if path:
            # The file system takes it
            os.makedirs(os.path.dirname(path), exist_ok=True)
            assert not os.path.isdir(path), context
            open(path, 'ab').close()
            os.remove(path)
