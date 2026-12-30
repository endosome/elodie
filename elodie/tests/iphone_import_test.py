"""Faults found by importing the photos of an iPhone with --trash: imports
which are killed, a second edit of a Live Photo, and edited pictures without a
date."""
import os
import shutil

import unittest.mock as mock

import pytest

from click.testing import CliRunner

import helper
from elodie import prefetch, workers
from elodie.external.pyexiftool import ExifTool
from elodie.localstorage import Db
from elodie.tests.elodie_test import elodie

OTHER_IDENTIFIER = '11111111-2222-3333-4444-555555555555'


class Killed(BaseException):
    """Ends the import where it is, like a kill or a power cut."""


@pytest.fixture(autouse=True)
def threads(monkeypatch):
    # Fewer files than an import without --trash prepares ahead
    monkeypatch.setattr(prefetch, 'MINIMUM_FILES', 8)
    monkeypatch.delenv('ELODIE_WORKERS', raising=False)
    yield
    workers.workers = None


@pytest.fixture
def folders(tmp_path):
    (tmp_path / 'source').mkdir()
    return tmp_path / 'source', tmp_path / 'library'


def _photos(folder, count):
    with open(helper.get_file('plain.jpg'), 'rb') as f:
        content = f.read()
    for i in range(count):
        path = folder / ('photo%02d.jpg' % i)
        path.write_bytes(content + str(i).encode())
        os.utime(str(path), (1500000000 + i, 1500000000 + i))


def _import(source, library, *options):
    with mock.patch.object(elodie, 'send2trash', side_effect=os.remove):
        result = CliRunner().invoke(elodie._import, [
            '--destination', str(library), '--trash'] + list(options) + [str(source)])
    assert not isinstance(result.exception, Exception), result.exception
    return result


def _names(folder):
    return sorted(p.name for p in folder.rglob('*') if p.is_file())


def _on_disk():
    """The checksums which another program finds in the hash db."""
    return dict(Db().all())


def test_files_are_trashed_after_their_checksums_are_on_the_disk(folders, monkeypatch):
    source, library = folders
    _photos(source, 6)
    monkeypatch.setattr(elodie.DelayedTrash, 'interval', 0)
    missing = []

    def trash(path):
        if Db.shared().checksum(path) not in _on_disk():
            missing.append(path)
        os.remove(path)
    with mock.patch.object(elodie, 'send2trash', side_effect=trash) as send2trash:
        result = CliRunner().invoke(elodie._import, ['--destination', str(library), '--trash', str(source)])

    assert result.exit_code == 0, result.output
    assert send2trash.call_count == 6 and missing == []
    assert _names(source) == [] and len(_names(library)) == 6


def test_nothing_is_trashed_when_the_checksums_cannot_be_written(folders):
    source, library = folders
    _photos(source, 3)
    with mock.patch.object(Db, 'flush', side_effect=OSError('disk full')):
        result = _import(source, library)

    assert result.exit_code == 1
    assert len(_names(source)) == 3


def _kill_import(source, library, when):
    """An import which ends without its last steps: what it did not write yet
    is lost."""
    flush = Db.flush
    dead = []

    def flushed(self):
        if when == 'before the checksums are written':
            dead.append(True)
        if dead:
            raise OSError('killed')
        flush(self)

    def trash(path):
        dead.append(True)
        raise Killed()
    with mock.patch.object(Db, 'flush', flushed), \
            mock.patch.object(Db, 'update_hash_db'), \
            mock.patch.object(elodie, 'send2trash', side_effect=trash):
        try:
            CliRunner().invoke(elodie._import, ['--destination', str(library), '--trash', str(source)])
        except Killed:
            pass
        Db._shared = None


@pytest.mark.parametrize('when', ['before the checksums are written', 'before the files are trashed'])
def test_a_killed_import_can_be_repeated(folders, when):
    source, library = folders
    _photos(source, 5)
    helper.create_live_photo(str(source))
    _kill_import(source, library, when)
    first = _names(library)
    assert len(first) == 7 and len(_names(source)) == 7
    assert (len(_on_disk()) == 0) == (when == 'before the checksums are written')

    result = _import(source, library)

    # Nothing is lost, nothing is there twice
    assert result.exit_code == 0, result.output
    assert _names(library) == first and _names(source) == []


def _other_live_photo(source):
    """Another edit of the photo: the same name and date, another identifier."""
    photo, _ = helper.create_live_photo(str(source), name='IMG_E1234', content_identifier=OTHER_IDENTIFIER)
    ExifTool().execute(b'-overwrite_original', b'-Apple:ContentIdentifier=' + OTHER_IDENTIFIER.encode(),
                       b'-Artist=another edit', photo.encode())


def test_a_second_edit_of_a_live_photo_keeps_its_picture_and_video_together(folders):
    source, library = folders
    helper.create_live_photo(str(source), name='IMG_E1234')
    _import(source, library)
    first = _names(library)
    _other_live_photo(source)

    result = _import(source, library)

    assert result.exit_code == 0, result.output
    assert _names(source) == []
    second = [name for name in _names(library) if name not in first]
    assert [os.path.splitext(name)[0][-2:] for name in second] == ['-1', '-1'], second
    assert len({os.path.splitext(name)[0] for name in second}) == 1
    assert len(_names(library)) == 4


def test_the_video_of_a_second_edit_follows_its_photo_when_only_its_name_is_taken(folders):
    # The first edit was imported without its picture
    source, library = folders
    _other_live_photo(source)
    _import(source, library)
    (picture,) = library.rglob('*.heic')
    picture.unlink()
    helper.create_live_photo(str(source), name='IMG_E1234')

    result = _import(source, library)

    assert result.exit_code == 0, result.output
    names = [os.path.splitext(name) for name in _names(library)]
    assert _names(source) == [] and len(names) == 3
    assert sorted(ext.lower() for stem, ext in names if stem.endswith('-1')) == ['.heic', '.mov'], names


def _edited(source, original, **times):
    path = source / 'IMG_E1234.jpg'
    shutil.copyfile(helper.get_file('plain.jpg'), str(path))
    ExifTool().execute(b'-overwrite_original', b'-all=', str(path).encode())
    os.utime(str(path), (1700000000, 1700000000))
    shutil.copyfile(helper.get_file(original), str(source / 'IMG_1234.jpg'))
    ExifTool().execute(
        b'-overwrite_original', b'-EXIF:DateTimeOriginal=2019:05:26 10:33:20',
        b'-GPSLatitude=52.2', b'-GPSLatitudeRef=N', b'-GPSLongitude=21.0', b'-GPSLongitudeRef=E',
        str(source / 'IMG_1234.jpg').encode())
    return path


def _data(library, name):
    (path,) = [p for p in library.rglob('*') if name in p.name]
    photo = elodie.Photo(str(path))
    return path, photo.get_exif_date_taken()[0], photo.get_coordinate('latitude'), photo.get_coordinate('longitude')


def test_an_edited_picture_without_a_date_gets_the_one_of_its_original(folders):
    source, library = folders
    _edited(source, 'plain.jpg')

    assert _import(source, library).exit_code == 0

    path, date, latitude, longitude = _data(library, 'img_e1234')
    original = _data(library, 'img_1234')[0]
    assert path.name.startswith('2019-05-26_10-33-20') and path.parent == original.parent
    # Written to it as well, other programs read it there
    assert tuple(date[:6]) == (2019, 5, 26, 10, 33, 20)
    assert (round(latitude, 1), round(longitude, 1)) == (52.2, 21.0)


def test_an_edited_picture_with_a_date_or_without_its_original_keeps_its_own(folders):
    source, library = folders
    path = _edited(source, 'plain.jpg')
    ExifTool().execute(b'-overwrite_original', b'-EXIF:DateTimeOriginal=2020:01:02 03:04:05', str(path).encode())
    assert _import(source, library).exit_code == 0
    assert _data(library, 'img_e1234')[0].name.startswith('2020-01-02_03-04-05')

    other = library.parent / 'other'
    path = _edited(source, 'plain.jpg')
    (source / 'IMG_1234.jpg').unlink()
    assert _import(source, other).exit_code == 0
    assert _data(other, 'img_e1234')[1] is None
