"""Which files the plugin uploads, without an account of Google. gh-336"""
import json
import shutil
import subprocess
import sys

import unittest.mock as mock

import pytest

import helper
from elodie.tests.elodie_test import elodie_path

pytest.importorskip('google_auth_oauthlib')

from elodie.plugins.googlephotos.googlephotos import GooglePhotos  # noqa: E402


@pytest.fixture
def run(tmp_path, monkeypatch):
    application = tmp_path / 'application'
    application.mkdir()
    (application / 'config.ini').write_text(
        '[Plugins]\nplugins=GooglePhotos\n[PluginGooglePhotos]\nsecrets_file=/none\nauth_file=/none\n')
    monkeypatch.setenv('ELODIE_APPLICATION_DIRECTORY', str(application))

    def run(*args):
        result = subprocess.run([sys.executable, elodie_path] + [str(a) for a in args],
                                capture_output=True, text=True, cwd=str(tmp_path))
        assert result.returncode == 0, result.stdout + result.stderr
        return result
    run.queue_file = application / 'plugins' / 'googlephotos.json'
    run.queue = lambda: json.loads(run.queue_file.read_text())
    return run


def _photo(library):
    (path,) = library.rglob('*.jpg')
    return str(path)


@pytest.mark.parametrize('destination', ['relative', 'absolute'])
def test_updated_photo_is_uploaded_once(tmp_path, run, destination):
    library = tmp_path / 'library'
    source = shutil.copy(helper.get_file('plain.jpg'), str(tmp_path))
    run('import', '--destination', library if destination == 'absolute' else 'library', source)
    imported = _photo(library)
    assert len(run.queue()) == 1

    # Not uploaded yet, it is in the queue with its new path
    run('update', '--dry-run', '--album', 'Trip', imported)
    assert len(run.queue()) == 1 and 'Trip' not in str(run.queue())
    run('update', '--album', 'Trip', imported)
    assert list(run.queue()) == [_photo(library)]
    # Its path stays the same
    run('update', '--time', '2015-12-05 00:59:26', _photo(library))
    assert list(run.queue()) == [_photo(library)]

    # Uploaded
    run.queue_file.write_text('{}')
    run('update', '--title', 'Sea', _photo(library))
    assert run.queue() == {}


def test_batch_uploads_an_updated_photo_which_was_waiting(tmp_path, monkeypatch):
    plugin = GooglePhotos()
    plugin.db.db_file = str(tmp_path / 'queue.json')
    (tmp_path / 'queue.json').write_text('{}')
    plugin.after('/a.jpg', '/library', '/library/a.jpg', {'extension': 'jpg', 'original_name': 'a.jpg'})
    plugin.after_update('/library/a.jpg', '/library', '/library/Trip/a.jpg', {})
    # Neither changes for another file or for one which stays where it is
    plugin.after_update('/library/c.jpg', '/library', '/library/Trip/c.jpg', {})
    plugin.after_update('/library/Trip/a.jpg', '/library', '/library/Trip/a.jpg', {})
    assert plugin.db.get_all() == {'/library/Trip/a.jpg': 'a.jpg'}
    with mock.patch.object(plugin, 'upload', return_value=True) as upload:
        assert plugin.batch() == (True, 1)
        plugin.after_update('/library/Trip/a.jpg', '/library', '/library/b.jpg', {})
        assert plugin.batch() == (True, 0)
    upload.assert_called_once_with('/library/Trip/a.jpg')
