"""python -m elodie.tools.add_original_name, for libraries of old versions."""
import os
import shutil
import subprocess
import sys

import pytest

import helper
from elodie.external.pyexiftool import ExifTool
from elodie.tests.elodie_test import elodie_path
from elodie.tools.add_original_name import parse_original_name_from_media


@pytest.mark.parametrize('base_name, title, expected', [
    ('2015-07-23_04-31-12-img_9414', None, 'img_9414.jpg'),
    ('2015-07-23_04-31-12-img_9414-my-test', 'My test', 'img_9414.jpg'),
    ('img_9414', None, None)])
def test_parse(base_name, title, expected):
    assert parse_original_name_from_media({'base_name': base_name, 'title': title, 'extension': 'jpg'}) == expected


def test_run(tmp_path):
    folder = tmp_path / 'library'
    folder.mkdir()
    old = shutil.copy(helper.get_file('plain.jpg'), str(folder / '2015-12-05_00-59-26-img_1.jpg'))
    named = shutil.copy(helper.get_file('with-original-name.jpg'), str(folder / 'b.jpg'))
    before = helper.checksum(named)

    result = subprocess.run([sys.executable, '-m', 'elodie.tools.add_original_name', str(folder)],
                            capture_output=True, text=True, cwd=os.path.dirname(elodie_path))

    assert result.returncode == 0, result.stderr
    assert 'already has OriginalFileName' in result.stdout
    assert ExifTool().get_tag('XMP:OriginalFileName', old) == 'img_1.jpg'
    assert helper.checksum(named) == before
    assert len(os.listdir(str(folder))) == 2
