"""update --remove album|title. gh-142"""
import os
import shutil

import pytest

from click.testing import CliRunner

import helper
from elodie.external.pyexiftool import ExifTool
from elodie.localstorage import Db
from elodie.media.base import get_all_subclasses, Base
from elodie.tests.elodie_test import elodie


def _run(command, *args):
    result = CliRunner().invoke(command, [str(a) for a in args])
    Db.reset_shared()
    return result


def _files(library):
    return [os.path.relpath(str(p), str(library)).replace(os.sep, '/') for p in library.rglob('*.*') if p.is_file()]


def _metadata(library, name):
    return Base.get_class_by_file(str(library / name), get_all_subclasses()).get_metadata()


@pytest.fixture(params=['plain.jpg', 'photo.heic', 'video.mov', 'audio.m4a', 'valid.txt'])
def library(request, tmp_path):
    """A library with one file, its album is Trip and its title Sea."""
    source = shutil.copy(helper.get_file(request.param), str(tmp_path))
    library = tmp_path / 'library'
    assert _run(elodie._import, '--destination', library, source).exit_code == 0
    # valid.txt has a title
    before = _files(library)[0].replace('-sample-title', '')
    (path,) = _files(library)
    result = _run(elodie._update, '--album', 'Trip', '--title', 'Sea', library / path)
    assert result.exit_code == 0, result.output
    (path,) = _files(library)
    assert '/Trip/' in path and '-sea.' in path
    library_and_names = (library, path, before)
    return library_and_names


def test_remove_both(library):
    library, path, before = library
    result = _run(elodie._update, '--remove', 'album', '--remove', 'title', library / path)
    assert result.exit_code == 0, result.output
    assert _files(library) == [before]
    assert not _metadata(library, before)['album'] and not _metadata(library, before)['title']
    # Nothing to remove anymore
    assert _run(elodie._update, '--remove', 'album', '--remove', 'title', library / before).exit_code == 0
    assert _files(library) == [before]
    assert _run(elodie._verify).exit_code == 0


def test_remove_one(library):
    library, path, before = library
    assert _run(elodie._update, '--remove', 'title', library / path).exit_code == 0
    (path,) = _files(library)
    assert '/Trip/' in path and 'sea' not in path
    assert _run(elodie._update, '--remove', 'album', '--title', 'Sun', library / path).exit_code == 0
    (path,) = _files(library)
    assert '/Trip/' not in path and '-sun.' in path


@pytest.mark.parametrize('options', [['--album', ''], ['--title', ''], ['--album', 'x', '--remove', 'album'], ['--remove', 'time']])
def test_wrong_options_change_nothing(library, options):
    library, path, before = library
    checksum = helper.checksum(str(library / path))
    assert _run(elodie._update, *options, library / path).exit_code == 2
    assert _files(library) == [path] and helper.checksum(str(library / path)) == checksum


def test_an_empty_album_is_not_removed(library):
    library, path, before = library
    assert _run(elodie._update, '--album', '', '--title', 'Sun', library / path).exit_code == 0
    (path,) = _files(library)
    assert '/Trip/' in path and '-sun.' in path


def test_dry_run(library):
    library, path, before = library
    checksum = helper.checksum(str(library / path))
    result = _run(elodie._update, '--dry-run', '--remove', 'album', '--remove', 'title', library / path)
    assert '"destination":"%s"' % (library / before) in result.output.replace(os.sep, '/')
    assert _files(library) == [path] and helper.checksum(str(library / path)) == checksum


def test_the_album_is_removed_from_all_tags(tmp_path):
    folder = tmp_path / '2015-12-Dec' / 'Trip'
    folder.mkdir(parents=True)
    path = shutil.copy(helper.get_file('plain.jpg'), str(folder))
    ExifTool().set_tags({'XMP-xmpDM:Album': 'Trip', 'XMP-elodie:Album': 'Old'}, path)
    os.remove(path + '_original')
    assert _run(elodie._update, '--remove', 'album', path).exit_code == 0
    (path,) = _files(tmp_path)
    assert not _metadata(tmp_path, path)['album']
