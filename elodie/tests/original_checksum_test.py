"""The checksum of the original in the copy of the library. gh-311"""
import os
import shutil
import sys

import pytest

from click.testing import CliRunner

import helper
from elodie.external.pyexiftool import ExifTool
from elodie.localstorage import Db
from elodie.tests.elodie_test import elodie

KEY = 'XMP:OriginalChecksum'


def _run(command, *args):
    result = CliRunner().invoke(command, [str(a) for a in args])
    Db.reset_shared()
    return result


def _import(source, library, *options):
    return _run(elodie._import, *options, '--destination', library, source)


def _generate_db(library, forget=True):
    if forget:
        Db.shared().reset_hash_db()
        Db.shared().update_hash_db()
        Db.reset_shared()
    result = _run(elodie._generate_db, '--source', library)
    assert result.exit_code == 0, result.output
    return result


def _files(library):
    return sorted(str(p) for p in library.rglob('*.*') if p.is_file())


def _copy(name, folder, new_name=None):
    folder.mkdir(exist_ok=True)
    return shutil.copy(helper.get_file(name), str(folder / (new_name or name)))


@pytest.mark.parametrize('workers', ['0', '2'])
def test_originals_are_known_after_generate_db(tmp_path, monkeypatch, workers):
    monkeypatch.setattr('elodie.prefetch.MINIMUM_FILES', 1)
    monkeypatch.setattr('elodie.prefetch.FILES_PER_WORKER', 1)
    monkeypatch.setenv('ELODIE_WORKERS', workers)
    source, library = tmp_path / 'source', tmp_path / 'library'
    names = ('plain.jpg', 'photo.heic', 'photo.png', 'video.mov', 'audio.m4a')
    originals = {helper.checksum(_copy(name, source)) for name in names}
    assert 'Success                        5' in _import(source, library).output
    files = _files(library)
    assert {ExifTool().get_tag(KEY, path) for path in files} == originals

    _generate_db(library)

    result = _import(source, library)
    assert 'Duplicate, not imported        5' in result.output, result.output
    assert _files(library) == files
    assert _run(elodie._verify).exit_code == 0


def test_the_checksum_is_the_one_of_the_imported_file(tmp_path):
    # A crop of a photo of the library has the checksum of its original. With
    #  it the original would be a duplicate of the crop, --trash deletes those
    _import(_copy('plain.jpg', tmp_path / 'source'), tmp_path / 'first')
    crop = str(tmp_path / 'source' / 'crop.jpg')
    shutil.copy(_files(tmp_path / 'first')[0], crop)
    ExifTool().execute(b'-overwrite_original', b'-EXIF:Artist=x', crop.encode())
    assert ExifTool().get_tag(KEY, crop) == helper.checksum(helper.get_file('plain.jpg'))

    _import(crop, tmp_path / 'second')

    (copy,) = _files(tmp_path / 'second')
    assert ExifTool().get_tag(KEY, copy) == helper.checksum(crop)
    _generate_db(tmp_path / 'second')
    assert 'Success                        1' in _import(tmp_path / 'source' / 'plain.jpg', tmp_path / 'second').output


def test_originals_of_older_imports_are_kept(tmp_path):
    source, library = tmp_path / 'source', tmp_path / 'library'
    original = _copy('plain.jpg', source)
    _import(original, library)
    (path,) = _files(library)
    # Like an older version imported it, and moved by the user
    ExifTool().execute(b'-overwrite_original', b'-%s=' % KEY.encode(), path.encode())
    moved = str(library / 'moved.jpg')
    db = Db.shared()
    db.replace_hash_db({helper.checksum(original): path, helper.checksum(path): path, 'a' * 64: '/gone.jpg'})
    db.update_hash_db()
    Db.reset_shared()
    shutil.move(path, moved)

    _generate_db(library, forget=False)

    assert dict(Db.shared().all()) == {helper.checksum(original): moved, helper.checksum(moved): moved}


def test_a_file_replaced_at_the_same_path_has_only_its_own_checksums(tmp_path):
    source, library = tmp_path / 'source', tmp_path / 'library'
    original = _copy('plain.jpg', source)
    _import(original, library)
    (path,) = _files(library)
    db = Db.shared()
    db.replace_hash_db(dict([('b' * 64, path)] + list(db.all())))
    db.update_hash_db()
    Db.reset_shared()

    _generate_db(library, forget=False)

    assert set(dict(Db.shared().all())) == {helper.checksum(original), helper.checksum(path)}


@pytest.mark.parametrize('workers', ['0', '3'])
def test_many_files(tmp_path, monkeypatch, workers):
    monkeypatch.setenv('ELODIE_WORKERS', workers)
    library = tmp_path / 'library'
    path = _copy('plain.jpg', library, '0.jpg')
    ExifTool().execute(b'-overwrite_original', b'-%s=%064d' % (KEY.encode(), 0), path.encode())
    with open(path, 'rb') as handle:
        content = handle.read()
    expected = {'%064d' % 0: path}
    for i in range(1, 130):
        expected['%064d' % i] = str(library / ('%d.jpg' % i))
        with open(expected['%064d' % i], 'wb') as handle:
            handle.write(content.replace(b'%064d' % 0, b'%064d' % i))

    _generate_db(library)

    found = dict(Db.shared().all())
    assert len(found) == 260 and {key: found.get(key) for key in expected} == expected


@pytest.mark.parametrize('value', ['x', 'A' * 64, 'a' * 65, 'a' * 64])
def test_only_a_checksum_is_read(tmp_path, value):
    path = _copy('plain.jpg', tmp_path / 'library')
    ExifTool().set_tags({KEY: value}, path)
    os.path.exists(path + '_original') and os.remove(path + '_original')
    # Undecodable names change how the output of ExifTool is decoded, only
    #  Linux allows them
    _copy('no-exif.jpg', tmp_path / 'library',
          os.fsdecode(b'caf\xe9.jpg') if sys.platform.startswith('linux') else 'b.jpg')

    _generate_db(tmp_path / 'library')

    assert (value in dict(Db.shared().all())) == (value == 'a' * 64)
    assert len(dict(Db.shared().all())) == (3 if value == 'a' * 64 else 2)


def test_a_file_with_an_original_name_is_not_changed(tmp_path):
    # Its copy has the checksum itself, nothing has to be written to it
    source = _copy('with-original-name.jpg', tmp_path / 'source')
    _import(source, tmp_path / 'library')
    (path,) = _files(tmp_path / 'library')
    assert helper.checksum(path) == helper.checksum(source)


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Other systems do not allow such names')
def test_undecodable_and_other_names_together(tmp_path):
    # Read together the first one changes how the second one is decoded
    library = tmp_path / 'library'
    expected = {}
    for i, name in enumerate((os.fsdecode(b'caf\xe9.jpg'), 'za\u017c\xf3\u0142\u0107.jpg', 'c.jpg')):
        path = _copy('plain.jpg', library, name)
        ExifTool().execute(b'-overwrite_original', b'-%s=%064d' % (KEY.encode(), i), os.fsencode(path))
        expected['%064d' % i] = path
    _generate_db(library)
    found = dict(Db.shared().all())
    assert {key: found.get(key) for key in expected} == expected


@pytest.mark.skipif(helper.is_windows(), reason='Windows does not allow such names')
def test_a_name_with_a_line_break_does_not_hide_the_others(tmp_path):
    library = tmp_path / 'library'
    path = _copy('plain.jpg', library, 'b.jpg')
    ExifTool().execute(b'-overwrite_original', b'-%s=%064d' % (KEY.encode(), 1), os.fsencode(path))
    _copy('plain.jpg', library, 'a\n-ver.jpg')
    _generate_db(library)
    assert dict(Db.shared().all()).get('%064d' % 1) == path
