"""[File] capitalization. gh-451"""
import shutil

import unittest.mock as mock

import pytest

from click.testing import CliRunner

import helper
from elodie.localstorage import Db
from elodie.tests.elodie_test import elodie


@pytest.mark.parametrize('capitalization, expected', [
    ('keep', '2015-12-05T00-59-26-IMG_Sea%s.jpg'), ('upper', '2015-12-05T00-59-26-IMG_SEA%s.JPG'),
    ('lower', '2015-12-05t00-59-26-img_sea%s.jpg'), (None, '2015-12-05t00-59-26-img_sea%s.jpg')])
def test_import_and_update(tmp_path, capitalization, expected):
    source = shutil.copy(helper.get_file('plain.jpg'), str(tmp_path / 'IMG_Sea.JPG'))
    config = {'File': {'date': '%Y-%m-%dT%H-%M-%S', 'name': '%date-%original_name-%title.%extension'}}
    if capitalization:
        config['File']['capitalization'] = capitalization
    library = tmp_path / 'library'

    def run(command, *args):
        result = CliRunner().invoke(command, [str(a) for a in args])
        Db.reset_shared()
        assert result.exit_code == 0, result.output
        (path,) = [p for p in library.rglob('*.*') if p.is_file()]
        return path

    def name(title):
        if capitalization == 'upper':
            title = title.upper()
        elif capitalization != 'keep':
            title = title.lower()
        return expected % title

    elodie.FILESYSTEM.cached_file_name_definition = None
    try:
        with mock.patch('elodie.filesystem.load_config', return_value=config):
            path = run(elodie._import, '--destination', library, source)
            assert path.name == name('')
            # The old title is removed from the name
            for title in ('My Trip', 'Other Trip'):
                path = run(elodie._update, '--title', title, path)
                assert path.name == name('-' + title.replace(' ', '-'))
            assert run(elodie._update, '--remove', 'title', path).name == name('')
    finally:
        elodie.FILESYSTEM.cached_file_name_definition = None
