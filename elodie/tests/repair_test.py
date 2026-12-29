"""Tests of elodie.repair, of the repair on import and of the repair command."""
import importlib.util
import os
import struct

import pytest
from click.testing import CliRunner

from elodie import constants
from elodie.localstorage import Db
from elodie.media.photo import Photo
from elodie.repair import MAX_TAIL, repair, webp_end
from elodie.tests import helper

_spec = importlib.util.spec_from_file_location(
    'elodie_command_repair', os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'elodie.py'))
elodie = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(elodie)


def content_of(name):
    with open(helper.get_file(name), 'rb') as handle:
        return handle.read()


WEBP = content_of('photo.webp')


@pytest.fixture
def folders(tmp_path):
    Db.reset_shared()
    for name in ('source', 'library'):
        (tmp_path / name).mkdir()
    yield tmp_path
    Db.reset_shared()


def run(*arguments):
    result = CliRunner().invoke(elodie.main, [str(a) for a in arguments])
    Db.reset_shared()
    return result


def imported(folders):
    return [os.path.join(d, f) for d, _, files in os.walk(str(folders / 'library')) for f in files]


def do_import(folders, content, name='a.webp', *arguments):
    source = folders / 'source' / name
    source.write_bytes(content)
    result = run('import', '--destination', folders / 'library', *arguments, source)
    assert source.read_bytes() == content
    return result, imported(folders)


def test_the_end_of_a_webp():
    assert webp_end(WEBP) == len(WEBP)
    assert webp_end(WEBP + b'\1') == len(WEBP)
    assert webp_end(WEBP[:-20]) is None
    assert webp_end(b'RIFF' + WEBP[4:8] + b'AVI ' + WEBP[12:]) is None
    assert webp_end(WEBP[:4] + struct.pack('<I', len(WEBP) - 11) + WEBP[8:]) is None
    assert webp_end(b'') is None


@pytest.mark.parametrize('content', [
    WEBP, WEBP[:-20], WEBP + b'x' * (MAX_TAIL + 1), b'', content_of('plain.jpg') + b'\1', content_of('photo.png') + b'\1'])
def test_other_files_are_not_touched(tmp_path, content):
    path = tmp_path / 'a.webp'
    path.write_bytes(content)
    assert repair(str(path)) is None
    assert path.read_bytes() == content and os.listdir(str(tmp_path)) == ['a.webp']


def test_repair_removes_only_the_stray_bytes(tmp_path):
    path = tmp_path / 'a.webp'
    path.write_bytes(WEBP + b'\1')
    os.chmod(str(path), 0o640)
    os.utime(str(path), (1000000000, 1000000000))
    assert repair(str(path), apply_changes=False) == b'\1'
    assert path.read_bytes() == WEBP + b'\1'
    assert repair(str(path)) == b'\1'
    assert path.read_bytes() == WEBP
    assert path.stat().st_mtime == 1000000000 and path.stat().st_mode & 0o777 == 0o640
    assert os.listdir(str(tmp_path)) == ['a.webp']


def test_a_repair_which_fails_leaves_the_file(tmp_path, monkeypatch):
    path = tmp_path / 'a.webp'
    path.write_bytes(WEBP + b'\1')

    def fail(*_):
        raise OSError('disk full')
    monkeypatch.setattr('elodie.repair.os.replace', fail)
    with pytest.raises(OSError):
        repair(str(path))
    assert path.read_bytes() == WEBP + b'\1' and os.listdir(str(tmp_path)) == ['a.webp']


def test_import_repairs_its_copy(folders):
    result, files = do_import(folders, WEBP + b'\1', 'a.webp', '--album-from-folder')
    assert result.exit_code == 0 and len(files) == 1
    assert 'Repaired %s, removed 1 stray bytes after its end: 01' % files[0] in result.output
    photo = Photo(files[0])
    assert photo.get_original_name() == 'a.webp' and photo.get_album() == 'source'
    hashes = Db.shared().hash_db
    assert hashes[helper.checksum(str(folders / 'source' / 'a.webp'))] == files[0]
    assert hashes[helper.checksum(files[0])] == files[0]
    result, again = do_import(folders, WEBP + b'\1')
    assert result.exit_code == 0 and again == files and 'Repaired' not in result.output


def test_import_keeps_what_it_cannot_repair(folders):
    damaged = WEBP[:-20]
    result, files = do_import(folders, damaged)
    assert result.exit_code == 0 and len(files) == 1
    assert 'is damaged and was imported as it is' in result.output
    with open(files[0], 'rb') as handle:
        assert handle.read() == damaged


def test_import_of_a_healthy_photo_says_nothing(folders):
    result, files = do_import(folders, WEBP)
    assert result.exit_code == 0 and len(files) == 1
    assert 'epaired' not in result.output and 'damaged' not in result.output


def test_import_says_nothing_about_a_format_which_cannot_be_written(folders):
    result, _ = do_import(folders, b'\x1aE\xdf\xa3', 'a.mkv')
    assert 'damaged' not in result.output


def test_dry_run_of_an_import(folders, monkeypatch):
    monkeypatch.setattr(constants, 'dry_run', False)
    result, files = do_import(folders, WEBP + b'\1', 'a.webp', '--dry-run')
    assert result.exit_code == 0 and files == [] and 'Repaired' not in result.output


def test_repair_command(folders):
    library = folders / 'library'
    path = library / 'a.webp'
    path.write_bytes(WEBP + b'\1')
    (library / 'ok.webp').write_bytes(WEBP)
    result = run('repair', '--library', library, library)
    assert result.exit_code == 0 and 'Would repair 1 files, 0 errors' in result.output
    assert path.read_bytes() == WEBP + b'\1'
    assert run('repair', '--library', library, '--apply', library).exit_code == 2
    assert run('repair', '--library', library, '--backup', library / 'b', '--apply', library).exit_code == 2
    result = run('repair', '--library', library, '--backup', folders / 'kept', '--apply', library)
    assert result.exit_code == 0 and 'Repaired 1 files, 0 errors' in result.output
    assert path.read_bytes() == WEBP
    kept = os.listdir(str(folders / 'kept'))
    assert len(kept) == 1 and (folders / 'kept' / kept[0]).read_bytes() == WEBP + b'\1'
    assert Db.shared().hash_db[helper.checksum(str(path))] == str(path)
    outside = folders / 'source' / 'a.webp'
    outside.write_bytes(WEBP + b'\1')
    assert run('repair', '--library', library, outside).exit_code == 1


def test_import_repairs_a_photo_which_needs_no_metadata(folders):
    path = folders / 'named.webp'
    path.write_bytes(WEBP)
    assert Photo(str(path)).set_original_name('first.webp')
    result, files = do_import(folders, path.read_bytes() + b'\1')
    assert result.exit_code == 0 and 'Repaired' in result.output
    with open(files[0], 'rb') as handle:
        assert handle.read() == path.read_bytes()
