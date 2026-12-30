import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

import unittest.mock as mock

import pytest

from click.testing import CliRunner

import helper
from elodie import constants, log, prefetch, workers
from elodie.external.pyexiftool import ExifTool, ExifToolError
from elodie.localstorage import Db, checksum_of
from elodie.media.media import Media
from elodie.tests.elodie_test import elodie, elodie_path


@pytest.fixture(autouse=True)
def pool(monkeypatch):
    # The threads are also used for a few files
    monkeypatch.setattr(prefetch, 'MINIMUM_FILES', 1)
    monkeypatch.setattr(prefetch, 'FILES_PER_WORKER', 1)
    monkeypatch.setenv('ELODIE_WORKERS', '3')
    yield
    workers.workers = None


def _photos(folder, count, name='photo%02d.jpg'):
    content = open(helper.get_file('plain.jpg'), 'rb').read()
    paths = []
    for i in range(count):
        path = os.path.join(str(folder), name % i)
        with open(path, 'wb') as f:
            f.write(content + str(i).encode())
        os.utime(path, (1500000000 + i, 1500000000 + i))
        paths.append(path)
    return paths


def _import(source, destination, *options):
    result = CliRunner().invoke(elodie._import, [
        '--destination', str(destination)] + list(options) + [str(source)])
    assert not isinstance(result.exception, Exception), result.exception
    return result


def _tree(folder):
    tree = {}
    for directory, _, names in os.walk(str(folder)):
        for name in names:
            path = os.path.join(directory, name)
            stat = os.stat(path)
            tree[os.path.relpath(path, str(folder))] = (
                checksum_of(path), stat.st_mode, stat.st_mtime_ns)
    return tree


def _exiftool_children(parent=None):
    pids = set()
    for pid in filter(str.isdigit, os.listdir('/proc')):
        try:
            with open('/proc/%s/stat' % pid) as f:
                # pid (name) state parent
                ppid = int(f.read().rpartition(')')[2].split()[1])
            with open('/proc/%s/cmdline' % pid, 'rb') as f:
                command = f.read()
        except OSError:
            continue  # It exited
        if ppid == (parent or os.getpid()) and b'exiftool' in command:
            pids.add(int(pid))
    return pids


linux_only = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Uses /proc')


@pytest.mark.parametrize('options', [
    [], ['--allow-duplicates'], ['--trash'],
    ['--album-from-folder', '--time', '2020-06-01 12:00:00']])
def test_result_is_the_one_without_threads(tmp_path, options):
    source = tmp_path / 'source'
    source.mkdir()
    paths = _photos(source, 6)
    # A duplicate within the run, a photo with the same name in the library, a
    #  Live Photo, a video with the name of a photo, files which cannot be
    #  written, repaired or read, and a sidecar
    shutil.copy2(paths[0], str(source / 'photo00-copy.jpg'))
    (source / 'other').mkdir()
    _photos(source / 'other', 1, 'photo%02d.JPG')
    (source / 'other' / 'photo00.xmp').write_text('<x/>')
    helper.create_live_photo(str(source))
    shutil.copy2(helper.get_file('video.mov'), str(source / 'photo01.mov'))
    shutil.copy2(helper.get_file('video.mkv'), str(source))
    shutil.copy2(helper.get_file('valid.txt'), str(source))
    with open(helper.get_file('photo.webp'), 'rb') as f:
        (source / 'damaged.webp').write_bytes(f.read() + b'\0')
    (source / 'broken.jpg').write_bytes(b'no photo')
    os.chmod(paths[2], 0o444)

    results = []
    for count in ('0', '3'):
        copy = tmp_path / ('source' + count)
        shutil.copytree(str(source), str(copy / 'photos'))
        destination = tmp_path / ('library' + count)
        (tmp_path / ('app' + count)).mkdir()
        with mock.patch.dict(os.environ, {
                'ELODIE_WORKERS': count,
                'ELODIE_APPLICATION_DIRECTORY': str(tmp_path / ('app' + count))}), \
                mock.patch.object(elodie, 'send2trash', side_effect=os.remove):
            result = _import(copy / 'photos', destination, *options)
        hash_db = json.loads((tmp_path / ('app' + count) / 'hash.json').read_text())
        results.append((
            result.output.replace(str(copy), 'S').replace(str(destination), 'D'),
            _tree(destination), _tree(copy),
            [(key, value.replace(str(destination), 'D'))
             for key, value in hash_db.items()]))

    assert results[0][1], results[0][0]
    for expected, actual in zip(*results):
        assert actual == expected


def test_a_file_is_read_and_written_once_by_the_threads(tmp_path):
    (tmp_path / 'source').mkdir()
    _photos(tmp_path / 'source', 5)
    calls = []
    execute = ExifTool.execute

    def counted(self, *params):
        calls.append(('write' if b'-o' in params else 'read',
                      threading.current_thread() is threading.main_thread()))
        return execute(self, *params)
    with mock.patch.object(ExifTool, 'execute', counted):
        result = _import(tmp_path / 'source', tmp_path / 'library')

    assert 'Success                        5' in result.output, result.output
    assert sorted(calls) == [('read', False)] * 5 + [('write', False)] * 5, calls


def test_a_file_which_changes_after_it_was_prepared_is_read_again(tmp_path):
    (tmp_path / 'source').mkdir()
    paths = _photos(tmp_path / 'source', 4)
    import_file = elodie.import_file
    changed = {}

    def change_the_last(_file, *args, **kwargs):
        if _file == paths[0]:
            # Prepared already, then another program writes to it and sets
            #  its modification time back
            assert elodie.FILESYSTEM.prefetcher.peek(paths[3]).copy_path
            stat = os.stat(paths[3])
            shutil.copyfile(helper.get_file('with-title.jpg'), paths[3])
            os.utime(paths[3], ns=(stat.st_atime_ns, stat.st_mtime_ns))
            changed['checksum'] = checksum_of(paths[3])
        return import_file(_file, *args, **kwargs)
    with mock.patch.object(elodie, 'import_file', change_the_last):
        result = _import(tmp_path / 'source', tmp_path / 'library')

    assert 'Success                        4' in result.output, result.output
    imported = Db.shared().get_hash(changed['checksum'])
    assert imported is not None
    assert Media.get_class_by_file(
        imported, elodie.get_all_subclasses()).get_title() == 'Some Title'


def test_a_plugin_which_changes_the_source_before_it_is_copied(tmp_path):
    (tmp_path / 'source').mkdir()
    _photos(tmp_path / 'source', 3)

    def before(self, path, destination):
        with open(path, 'ab') as f:
            f.write(b'changed')
    with mock.patch.object(elodie.FILESYSTEM.plugins.__class__, 'run_all_before', before):
        _import(tmp_path / 'source', tmp_path / 'library')

    copies = [str(p) for p in (tmp_path / 'library').rglob('*.jpg')]
    assert len(copies) == 3
    assert all(open(p, 'rb').read().endswith(b'changed') for p in copies)


@pytest.mark.parametrize('problem', ['place', 'exiftool'])
def test_a_copy_which_cannot_be_used_is_made_again(tmp_path, problem):
    (tmp_path / 'source').mkdir()
    _photos(tmp_path / 'source', 4)
    if problem == 'place':
        # i.e. a folder of the library on another disk
        operation = elodie.FILESYSTEM._file_operation

        def failing(kind, *args):
            if kind == 'place':
                raise OSError(18, 'Invalid cross-device link')
            return operation(kind, *args)
        patched = mock.patch.object(elodie.FILESYSTEM, '_file_operation', side_effect=failing)
    else:
        patched = mock.patch.object(
            ExifTool, 'set_tags_batch', autospec=True, side_effect=lambda self, tags, files, output=None:
            (_ for _ in ()).throw(ExifToolError('crashed')) if output else original(self, tags, files))
    original = ExifTool.set_tags_batch
    with patched:
        result = _import(tmp_path / 'source', tmp_path / 'library')

    assert 'Success                        4' in result.output, result.output
    for path in (tmp_path / 'library').rglob('*.jpg'):
        assert ExifTool().get_tag('XMP:OriginalFileName', str(path)).startswith('photo')


@linux_only
def test_nothing_is_left_behind(tmp_path):
    (tmp_path / 'source').mkdir()
    _photos(tmp_path / 'source', 6)
    before = _exiftool_children()
    # A video with the name of a photo is prepared with it but not used then
    shutil.copy2(helper.get_file('video.mov'), str(tmp_path / 'source' / 'photo00.mov'))

    _import(tmp_path / 'source', tmp_path / 'library')
    assert _exiftool_children() == before
    assert elodie.FILESYSTEM.prefetcher is None
    assert not [n for n in os.listdir(str(tmp_path / 'library')) if n.startswith('.')]

    # Also after an exception, all are duplicates or prepared
    with mock.patch.object(elodie, 'report_live_photo_videos', side_effect=KeyboardInterrupt):
        CliRunner().invoke(elodie._import, [
            '--allow-duplicates', '--destination', str(tmp_path / 'library2'), str(tmp_path / 'source')])
    assert _exiftool_children() == before
    assert not list((tmp_path / 'library2').glob('.*'))


def test_no_empty_library_is_left_when_nothing_was_imported(tmp_path):
    (tmp_path / 'source').mkdir()
    _photos(tmp_path / 'source', 3)
    with mock.patch.object(elodie.FILESYSTEM, 'process_file', return_value=None):
        _import(tmp_path / 'source', tmp_path / 'library')

    assert not (tmp_path / 'library').exists()


def test_dry_run_writes_nothing(tmp_path):
    (tmp_path / 'source').mkdir()
    _photos(tmp_path / 'source', 5)
    try:
        result = _import(tmp_path / 'source', tmp_path / 'library', '--dry-run')
    finally:
        constants.dry_run = False

    assert 'Success                        5' in result.output, result.output
    assert not (tmp_path / 'library').exists()


def test_messages_of_a_prepared_file_are_printed_once_and_in_order(tmp_path):
    (tmp_path / 'source').mkdir()
    _photos(tmp_path / 'source', 4)
    prepare_media = elodie.prepare_media

    def talking(path, *args, **kwargs):
        log.all('reading %s' % os.path.basename(path))
        return prepare_media(path, *args, **kwargs)
    with mock.patch.object(elodie, 'prepare_media', talking):
        result = _import(tmp_path / 'source', tmp_path / 'library')

    lines = [line for line in result.output.split('\n') if 'photo' in line]
    assert len(lines) == 8, result.output
    for i in range(4):
        assert lines[2 * i] == 'reading photo%02d.jpg' % i, lines
        assert ' -> ' in lines[2 * i + 1], lines


def test_old_folders_of_killed_imports_are_removed(tmp_path):
    (tmp_path / 'source').mkdir()
    _photos(tmp_path / 'source', 3)
    library = tmp_path / 'library'
    old, new, other = (library / (prefetch.STAGING_PREFIX + n) for n in ('old', 'new', 'other'))
    for folder, name in ((old, '1.elodie-tmp'), (new, '1.elodie-tmp'), (other, 'photo.jpg')):
        folder.mkdir(parents=True)
        (folder / name).write_bytes(b'x')
    for folder in (old, other):
        os.utime(str(folder), (1500000000, 1500000000))

    _import(tmp_path / 'source', library)

    # Another import may use the new one, the other one has a photo in it
    assert not old.exists()
    assert (new / '1.elodie-tmp').exists()
    assert (other / 'photo.jpg').exists()


@linux_only
def test_an_exiftool_which_is_killed_during_an_import(tmp_path):
    (tmp_path / 'source').mkdir()
    paths = _photos(tmp_path / 'source', 30)
    import_file = elodie.import_file
    before = _exiftool_children()

    def kill(_file, *args, **kwargs):
        if _file in (paths[2], paths[15]):
            for pid in _exiftool_children() - before:
                os.kill(pid, signal.SIGKILL)
        return import_file(_file, *args, **kwargs)
    with mock.patch.object(elodie, 'import_file', kill):
        result = _import(tmp_path / 'source', tmp_path / 'library')

    assert 'Success                       30' in result.output, result.output
    for path in (tmp_path / 'library').rglob('*.jpg'):
        assert ExifTool().get_tag('XMP:OriginalFileName', str(path)).startswith('photo')
    assert _exiftool_children() == before


@linux_only
@pytest.mark.parametrize('name', ['SIGINT', 'SIGTERM', 'SIGKILL'])
def test_a_stopped_import_leaves_no_process_and_can_be_repeated(tmp_path, name):
    (tmp_path / 'source').mkdir()
    (tmp_path / 'app').mkdir()
    # tmp_path of pytest can be long, 60 files take long enough
    _photos(tmp_path / 'source', 60)
    arguments = [sys.executable, elodie_path, 'import', '--workers', '3',
                 '--destination', str(tmp_path / 'library'), str(tmp_path / 'source')]
    environment = dict(os.environ, ELODIE_APPLICATION_DIRECTORY=str(tmp_path / 'app'), PYTHONUNBUFFERED='1')
    process = subprocess.Popen(
        arguments, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True)
    try:
        for _ in range(5):
            assert ' -> ' in process.stdout.readline()
        children = _exiftool_children(process.pid)
        assert len(children) == 4, children
        process.send_signal(getattr(signal, name))
        output, _ = process.communicate(timeout=30)
    finally:
        process.kill()
    for _ in range(100):
        left = [pid for pid in children if os.path.exists('/proc/%s/cmdline' % pid) and
                b'exiftool' in open('/proc/%s/cmdline' % pid, 'rb').read()]
        if not left:
            break
        time.sleep(0.1)
    assert not left

    copies = [p for p in (tmp_path / 'library').rglob('*.jpg')]
    assert 5 <= len(copies) < 60
    if name != 'SIGKILL':
        assert 'Traceback' not in output, output
        assert not list((tmp_path / 'library').glob('.*'))
        repeated = subprocess.run(arguments, env=environment, capture_output=True, text=True)
        assert repeated.returncode == 0, repeated
        assert 'Error                          0' in repeated.stdout
        assert len(list((tmp_path / 'library').rglob('*.jpg'))) == 60


def test_few_files_need_no_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(prefetch, 'MINIMUM_FILES', 8)
    (tmp_path / 'source').mkdir()
    _photos(tmp_path / 'source', 7)
    with mock.patch.object(ExifTool, 'another', side_effect=AssertionError):
        result = _import(tmp_path / 'source', tmp_path / 'library')
    assert 'Success                        7' in result.output, result.output


def test_number_of_workers(monkeypatch, capsys):
    from elodie.config import load_config
    config = {'Performance': {'workers': '7'}}
    with mock.patch('elodie.workers.load_config', return_value=config):
        assert workers.count() == 3
        monkeypatch.delenv('ELODIE_WORKERS')
        assert workers.count() == 7
        config['Performance']['workers'] = 'many'
        assert workers.count() == min(4, workers.available_cpus())
        assert 'must be a number, not many' in capsys.readouterr().err
        workers.workers = 0
        assert workers.count() == 0


@pytest.mark.parametrize('count', ['0', '3'])
def test_ordered_map(monkeypatch, count):
    monkeypatch.setenv('ELODIE_WORKERS', count)
    taken = []

    def items():
        for i in range(100):
            taken.append(i)
            yield i

    def function(i):
        time.sleep(0.002 * (i % 3))
        if i == 5:
            raise OSError('five')
        return i * 2
    results = []
    for item, result, error in workers.ordered_map(function, items()):
        results.append((item, result, str(error or '')))
        # Not all items are taken at once
        assert len(taken) <= len(results) + 13
    assert results == [(i, None if i == 5 else i * 2, 'five' if i == 5 else '') for i in range(100)]


def test_ordered_map_is_stopped_by_an_interrupt():
    stopped = threading.Event()

    def function(i):
        if i == 3:
            raise KeyboardInterrupt
        return i
    with pytest.raises(KeyboardInterrupt):
        list(workers.ordered_map(function, range(100), stopped))
    assert stopped.is_set()


@pytest.mark.parametrize('key, folder, ahead', [
    (None, '%date/%album|%location', True), (None, '%date', False), ('key', '%date/%album|%location', False)])
def test_places_are_looked_up_by_the_threads(tmp_path, key, folder, ahead):
    from elodie import geolocation
    (tmp_path / 'source').mkdir()
    # Two places, both twice
    for i, path in enumerate(_photos(tmp_path / 'source', 4)):
        ExifTool().execute(
            b'-overwrite_original', b'-EXIF:GPSLatitude=%d' % (50 + i % 2), b'-EXIF:GPSLatitudeRef=N',
            b'-EXIF:GPSLongitude=20', b'-EXIF:GPSLongitudeRef=E', path.encode())
    threads = []

    def place_name(lat, lon):
        threads.append(threading.current_thread() is threading.main_thread())
        return {'city': 'City %d' % lat, 'default': 'City %d' % lat}
    config = {'Directory': {'date': '%Y', 'location': '%city', 'full_path': folder}}
    elodie.FILESYSTEM.cached_folder_path_definition = None
    try:
        with mock.patch('elodie.filesystem.load_config', return_value=config), \
                mock.patch.object(geolocation, 'get_key', return_value=key), \
                mock.patch.object(geolocation, 'lookup', side_effect=lambda lat, lon: {
                    'address': {'city': 'City %d' % lat}}) as lookup, \
                mock.patch.object(geolocation, 'exiftool_place_name', side_effect=place_name):
            result = _import(tmp_path / 'source', tmp_path / 'library')
    finally:
        elodie.FILESYSTEM.cached_folder_path_definition = None

    assert 'Success                        4' in result.output, result.output
    assert threads == ([False, False] if ahead else [])
    # Billed, only when it is needed
    assert lookup.call_count == (2 if key else 0)
    expected = {'2015'} if folder == '%date' else {'City 50', 'City 51'}
    assert {p.parent.name for p in (tmp_path / 'library').rglob('*.jpg')} == expected
