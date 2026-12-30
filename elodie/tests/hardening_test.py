"""File names, metadata and messages which must do no harm."""
import json
import os
import random
import shutil
import stat
import subprocess
import sys

from math import cos, radians, sqrt

import unittest.mock as mock

import pytest

from click.testing import CliRunner

import helper
from elodie import geolocation, localstorage
from elodie.external.pyexiftool import ExifTool, file_argument, output_argument
from elodie.localstorage import Db
from elodie.media.photo import Photo
from elodie.tests.elodie_test import elodie, elodie_path

not_on_windows = pytest.mark.skipif(helper.is_windows(), reason='Windows does not allow such names')


def _import(source, destination, *options):
    return CliRunner().invoke(elodie._import, ['--destination', str(destination)] + list(options) + [str(source)])


def _imported(library):
    return sorted(os.path.relpath(str(p), str(library)) for p in library.rglob('*.*') if p.is_file())


@not_on_windows
@pytest.mark.parametrize('workers', ['0', '2'])
def test_a_file_name_cannot_run_code(tmp_path, monkeypatch, workers):
    # ExifTool reads one argument per line: -if in the name of a file ran Perl
    monkeypatch.setattr('elodie.prefetch.MINIMUM_FILES', 1)
    monkeypatch.setattr('elodie.prefetch.FILES_PER_WORKER', 1)
    monkeypatch.setenv('ELODIE_WORKERS', workers)
    monkeypatch.chdir(tmp_path)
    source = tmp_path / 'source'
    source.mkdir()
    name = "a\n-if\nopen(F,chr(62).'PWNED')\n.jpg"
    shutil.copy(helper.get_file('plain.jpg'), str(source / name))
    shutil.copy(helper.get_file('with-title.jpg'), str(source / 'good.jpg'))

    script = [sys.executable, elodie_path]
    result = subprocess.run(script + ['import', '--destination', str(tmp_path / 'library'), str(source)],
                            capture_output=True, text=True)
    updated = subprocess.run(script + ['update', '--title', 'x', str(source / name)], capture_output=True, text=True)

    assert not (tmp_path / 'PWNED').exists()
    assert result.returncode == updated.returncode == 1
    assert 'contains a line break. Rename it' in result.stderr
    assert 'contains a line break. Rename it' in updated.stderr
    # The other files are imported
    assert len(_imported(tmp_path / 'library')) == 1


def test_no_argument_of_exiftool_can_contain_a_line_break():
    for value in (b'-ver\n-execute', b'x\r-ver'):
        with pytest.raises(ValueError):
            ExifTool().execute(value)
    for read in (ExifTool().get_metadata, lambda p: ExifTool().get_tag('XMP:Title', p)):
        with pytest.raises(ValueError):
            read('/tmp/a\n-ver.jpg')


def test_file_arguments(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = os.fsencode(os.getcwd())
    assert file_argument('/a/-b.jpg') == b'/a/-b.jpg'
    for name in ('-b.jpg', '#1.jpg', ' a.jpg', 'a/../b.jpg'):
        assert file_argument(name) == folder + b'/' + name.encode()
    assert output_argument('/100%d/%f.jpg') == b'/100%%d/%%f.jpg'


@not_on_windows
@pytest.mark.parametrize('name', ['#1.jpg', ' a.jpg', '-b.jpg', b'caf\xe9.jpg', '$HOME `id` "q" \'s\' %d.jpg'])
def test_import_a_file_with_an_unusual_relative_name(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    name = os.fsdecode(name)
    shutil.copy(helper.get_file('plain.jpg'), name)

    result = CliRunner().invoke(elodie._import, ['--destination', str(tmp_path / 'library'), '--', name])

    assert 'Success                        1' in result.output, result.output
    (imported,) = _imported(tmp_path / 'library')
    assert ExifTool().get_tag('XMP:OriginalFileName', str(tmp_path / 'library' / imported)) is not None


@pytest.mark.parametrize('tag, value, expected', [
    ('XMP-xmpDM:Album', 'Trip&#xA;Rome', 'Trip Rome'),
    ('XMP-xmpDM:Album', 'word ' * 70, ('word ' * 45).strip()),
    # Not cut within a character
    ('XMP-xmpDM:Album', '山' * 100, '山' * 75),
])
def test_folder_of_an_unusual_album(tmp_path, tag, value, expected):
    photo = str(tmp_path / 'photo.jpg')
    shutil.copy(helper.get_file('plain.jpg'), photo)
    ExifTool().execute(b'-E', b'-overwrite_original', ('-%s=%s' % (tag, value)).encode(), photo.encode())

    first = _import(photo, tmp_path / 'library')
    again = _import(photo, tmp_path / 'library')

    assert 'Success                        1' in first.output, first.output
    assert 'Duplicate, not imported        1' in again.output, again.output
    (imported,) = _imported(tmp_path / 'library')
    assert imported.split(os.sep)[1] == expected


@pytest.mark.parametrize('title, name', [('word ' * 70, 'photo.JPG'), ('山' * 200, 'photo.jpg'), ('t', 'n' * 240 + '.jpg')])
def test_a_long_name_is_shortened(tmp_path, title, name):
    photo = str(tmp_path / name)
    shutil.copy(helper.get_file('plain.jpg'), photo)
    assert Photo(photo).set_title(title) or len(name) > 240
    sidecar = os.path.splitext(photo)[0] + '.xmp'
    open(sidecar, 'w').close()

    result = _import(photo, tmp_path / 'library')
    assert 'Success                        1' in result.output, result.output
    imported = _imported(tmp_path / 'library')
    assert len(imported) == 2, imported
    photo = str(tmp_path / 'library' / imported[0])
    assert photo.endswith('.jpg') and imported[1].endswith('.xmp')
    assert os.path.basename(photo).startswith('2015-12-05_00-59-26-' + name[:5].lower())
    # It can still be updated
    updated = CliRunner().invoke(elodie._update, ['--title', 'short', photo])
    assert 'Success                        1' in updated.output, updated.output


def test_a_name_which_fits_is_not_shortened():
    filesystem = elodie.FILESYSTEM
    assert filesystem.limit_file_name('n' * 230 + '.jpg') == 'n' * 230 + '.jpg'
    assert len(filesystem.limit_file_name('n' * 231 + '.jpg')) == 225


@pytest.mark.parametrize('template, title, original_name, expected', [
    # Upstream #520, the ) was taken for a separator
    ('%date-%original_name-%title.%extension', None, 'Sommen (72).JPG', '2015-sommen-(72).jpg'),
    ('%date-%original_name-%title.%extension', 'A (b)', 'c!.JPG', '2015-c!-a-(b).jpg'),
    ('%date-%title-%original_name.%extension', None, 'c.JPG', '2015-c.jpg'),
    ('%title-%date.%extension', None, 'c.JPG', '2015.jpg'),
    ('%title-%date.%extension', 'x', 'c.JPG', 'x-2015.jpg'),
    # A placeholder in a value is text
    ('%date-%original_name-%title.%extension', None, '100%title.JPG', '2015-100%title.jpg'),
    ('%original_name %date.%extension', None, r'a\1b.JPG', 'a-1b 2015.jpg'),
])
def test_file_name_template(template, title, original_name, expected):
    from elodie.filesystem import FileSystem
    filesystem = FileSystem()
    metadata = {'date_taken': (2015, 1, 1, 0, 0, 0, 0, 1, 0), 'title': title, 'extension': 'jpg',
                'original_name': original_name, 'base_name': 'x', 'album': None}
    with mock.patch('elodie.filesystem.load_config', return_value={'File': {'date': '%Y', 'name': template}}):
        assert filesystem.get_file_name(metadata) == expected


@pytest.mark.parametrize('key', ['SECRET123', 'SECRET/+1'])
def test_the_mapquest_key_is_in_no_message(monkeypatch, capsys, caplog, key):
    from elodie import constants
    monkeypatch.setattr(geolocation, '__KEY__', key)
    monkeypatch.setattr(constants, 'mapquest_base_url', 'http://127.0.0.1:9')
    monkeypatch.setattr(constants, 'debug', True)
    monkeypatch.setattr(geolocation, '__RETRY_BACKOFF__', 0)

    with caplog.at_level('DEBUG'):
        assert geolocation.lookup(lat=1, lon=2) is None

    output = capsys.readouterr()
    messages = output.out + output.err + caplog.text
    assert 'MapQuest lookup failed' in messages
    assert 'Retrying' in messages
    assert 'SECRET' not in messages, messages


def test_the_location_of_an_import_is_looked_up_once():
    # Each request to MapQuest costs money
    with mock.patch.object(geolocation, 'get_key', return_value='key'), \
            mock.patch.object(geolocation, 'lookup', return_value={'results': [{'locations': [
                {'latLng': {'lat': 1.0, 'lng': 2.0}, 'geocodeQuality': 'CITY'}]}]}) as lookup:
        for _ in range(3):
            assert geolocation.coordinates_by_name('Somewhere') == {'latitude': 1.0, 'longitude': 2.0}
    assert lookup.call_count == 1


@pytest.mark.parametrize('name, latitude', [
    ('Las Vegas, NV', 36), ('New York, NY', 40), ('San Jose, CA', 37), ('Warsaw, Poland', 52),
    # Found as it is, CA is Canada
    ('Toronto, CA', 43), ('Warsaw', None), ('Nowhereville', None)])
def test_places_of_exiftool(capsys, name, latitude):
    with mock.patch.object(geolocation, 'get_key', return_value=None):
        found = geolocation.coordinates_by_name(name)
    assert (found and int(found['latitude'])) == latitude
    error = capsys.readouterr().err
    assert ('There is more than one Warsaw' in error) == (name == 'Warsaw'), error


def _nearest_of_all(locations, latitude, longitude, threshold):
    # What get_location_name() did before it had an index
    closest, name = sys.maxsize, None
    for data in locations:
        lon1, lat1, lon2, lat2 = map(radians, [longitude, latitude, data['long'], data['lat']])
        x = (lon2 - lon1) * cos(0.5 * (lat2 + lat1))
        distance = 6371000 * sqrt(x * x + (lat2 - lat1) ** 2)
        if distance <= threshold and distance < closest:
            closest, name = distance, data['name']
    return name


def test_location_index_finds_what_a_scan_finds():
    generator = random.Random(1)
    db = Db()
    found = 0
    for i in range(1500):
        # Dense, with equal ones and the poles
        latitude = round(generator.choice([generator.uniform(50, 50.3), generator.uniform(-90, 90)]), 3)
        longitude = round(generator.uniform(10, 10.3), 3)
        for threshold in (0, 500, 3000):
            expected = _nearest_of_all(db.location_db, latitude, longitude, threshold)
            assert db.get_location_name(latitude, longitude, threshold) == expected
            found += expected is not None
        if i % 2:
            db.add_location(latitude, longitude, {'city': str(i)})
        if i == 700:
            db.location_db = db.location_db[:300]
    assert found > 500


@mock.patch('elodie.localstorage.WRITE_EVERY_CHANGES', 1)
def test_slow_writes_of_the_databases_are_rare():
    db = Db()
    now = [100.0]
    writes = []

    def slow(path, data, durable=True):
        now[0] += 1
        writes.append(now[0])
    with mock.patch('elodie.localstorage.time.monotonic', side_effect=lambda: now[0]), \
            mock.patch.object(Db, '_write', side_effect=slow):
        for i in range(1000):
            now[0] += 0.1
            db.add_hash(str(i), 'path')
            db.update_hash_db(periodically=True)
        # 100 s of work, a write takes 1 s
        assert 3 <= len(writes) <= 6, writes
        db.flush()
        assert db.pending_changes['hash'] == 0


@pytest.mark.skipif(helper.is_windows() or getattr(os, 'geteuid', lambda: 1)() == 0, reason='Permissions')
def test_a_file_which_cannot_be_read_does_not_stop_the_others(tmp_path):
    names = ['a.jpg', 'b.jpg', 'c.jpg']
    for i, name in enumerate(names):
        (tmp_path / name).write_bytes(b'photo%d' % i)
    CliRunner().invoke(elodie._generate_db, ['--source', str(tmp_path)])
    before = dict(Db().hash_db)
    Db._shared = None
    assert len(before) == 3
    os.chmod(str(tmp_path / 'b.jpg'), 0)

    verified = CliRunner().invoke(elodie._verify)
    generated = CliRunner().invoke(elodie._generate_db, ['--source', str(tmp_path)])

    for result in (verified, generated):
        assert result.exit_code == 1
        assert 'Success                        2' in result.output, result.output
        assert 'Error                          1' in result.output, result.output
    # It is still known, otherwise it would be imported again
    assert Db().hash_db == before


@pytest.mark.skipif(helper.is_windows(), reason='Permissions')
def test_only_the_user_can_read_a_new_application_directory(tmp_path):
    directory = str(tmp_path / 'home' / '.elodie')
    with mock.patch('elodie.constants.application_directory', return_value=directory):
        localstorage.create_application_directory()
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700


@pytest.mark.skipif(helper.is_windows(), reason='Permissions')
def test_only_the_user_can_read_the_google_photos_token(tmp_path):
    from elodie.plugins.googlephotos import googlephotos
    path = tmp_path / 'auth.json'
    path.write_text('{}')
    os.chmod(str(path), 0o644)
    plugin = googlephotos.GooglePhotos()
    plugin.auth_file, plugin.secrets_file = str(path), 'x'
    credentials = mock.Mock(token='t', refresh_token='r', id_token=None, scopes=[], token_uri='u', client_id='c',
                            client_secret='s')
    with mock.patch.object(googlephotos, 'InstalledAppFlow') as flow, mock.patch.object(googlephotos, 'AuthorizedSession'):
        flow.from_client_secrets_file.return_value.run_local_server.return_value = credentials
        plugin.set_session()
    assert json.loads(path.read_text())['refresh_token'] == 'r'
    assert stat.S_IMODE(os.stat(str(path)).st_mode) == 0o600


@not_on_windows
def test_files_inside_of_the_library_are_found_through_links(tmp_path):
    library, source = tmp_path / 'library', tmp_path / 'source'
    for folder in (library / 'a', source / 'a'):
        folder.mkdir(parents=True)
        (folder / 'x.jpg').write_bytes(b'')
    os.symlink(str(library / 'a' / 'x.jpg'), str(source / 'a' / 'link.jpg'))
    os.symlink(str(library / 'a'), str(source / 'folder'))
    files = [str(p) for p in (library / 'a' / 'x.jpg', source / 'a' / 'x.jpg', source / 'a' / 'link.jpg',
                              source / 'folder' / 'x.jpg')]
    expected = [f for f in files if not elodie.is_in_directory(f, str(library))]
    assert list(elodie.not_in_directory(files, str(library))) == expected == [files[1]]


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Other file systems do not allow such names')
def test_names_which_are_no_text_do_not_stop_an_import(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    for name in (b'caf\xe9.jpg', b'copy\xe9.jpg'):
        shutil.copy(helper.get_file('plain.jpg'), os.path.join(os.fsencode(str(source)), name))
    (source / os.fsdecode(b'broken\xe9.jpg')).write_bytes(b'')

    result = subprocess.run(
        [sys.executable, elodie_path, 'import', '--report', str(tmp_path / 'report'), '--destination',
         str(tmp_path / 'library'), str(source)], capture_output=True, text=True)

    assert 'Traceback' not in result.stderr, result.stderr
    for line in ('Success                        1', 'Error                          1', 'Duplicate, not imported        1'):
        assert line in result.stdout, result.stdout
    (imported,) = (tmp_path / 'library').rglob('*.jpg')
    assert (tmp_path / 'report').read_bytes() == os.fsencode(str(imported)) + b'\n'


def test_exiftool_output_which_is_not_utf_8_is_read_once():
    # The second command had no file, its output could not be parsed
    with mock.patch.object(ExifTool, 'execute', return_value=b'[{"XMP:Title": "caf\xe9"}]') as execute:
        assert ExifTool().execute_json('/photo.jpg') == [{'XMP:Title': 'caf\xe9'}]
    assert execute.call_count == 1


def test_a_text_file_is_imported_with_automatic_albums(tmp_path):
    from elodie.auto_albums import AutoAlbumsConfig
    with mock.patch.object(elodie, 'get_auto_albums_config', return_value=AutoAlbumsConfig()):
        result = _import(helper.get_file('valid.txt'), tmp_path / 'library')
    assert 'Success                        1' in result.output, result.output
