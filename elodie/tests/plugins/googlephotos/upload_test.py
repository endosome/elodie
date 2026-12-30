"""The requests to Google Photos and the login, with a fake session. The tests in googlephotos_test.py need an account."""
import json
import os
import stat

import unittest.mock as mock

import pytest

import helper

pytest.importorskip('google_auth_oauthlib')

from elodie import constants
from elodie.plugins.googlephotos import googlephotos

PHOTO = helper.get_file('plain.jpg')


def _response(status=200, content=b'token', body=None):
    return mock.Mock(status_code=status, content=content, json=mock.Mock(return_value=body))


def _created(message):
    return _response(body={'newMediaItemResults': [{'status': {'message': message}, 'mediaItem': {'id': '1'}}]})


@pytest.fixture
def plugin(tmp_path):
    plugin = googlephotos.GooglePhotos()
    plugin.db.db_file = str(tmp_path / 'queue.json')
    (tmp_path / 'queue.json').write_text('{}')
    plugin.session = mock.Mock(headers={})
    with mock.patch.object(plugin, 'set_session'):
        yield plugin


@pytest.mark.parametrize('message', ['Success', 'OK'])
def test_upload(plugin, message):
    plugin.session.post.side_effect = [_response(), _created(message)]
    assert plugin.upload(PHOTO)['mediaItem'] == {'id': '1'}

    upload, create = plugin.session.post.call_args_list
    with open(PHOTO, 'rb') as f:
        assert upload == mock.call(plugin.upload_url, f.read())
    assert plugin.session.headers['X-Goog-Upload-File-Name'] == 'plain.jpg'
    assert create[0][0] == plugin.media_create_url
    assert json.loads(create[0][1])['newMediaItems'][0]['simpleMediaItem'] == {'uploadToken': 'token'}


@pytest.mark.parametrize('responses', [
    [_response(status=429)], [_response(content=b'')], [_response(), _created('Failed')], [_response(), _response(body={})],
    [_response(), _response(body={'newMediaItemResults': [{}]})],
    [_response(), _response(body={'newMediaItemResults': [{'status': {}}]})]])
def test_a_photo_which_was_not_uploaded_stays_in_the_queue(plugin, responses, capsys):
    plugin.db.set(PHOTO, 'a')
    plugin.session.post.side_effect = responses
    assert plugin.batch() == (False, 0)
    assert list(plugin.db.get_all()) == [PHOTO]
    assert 'failed to upload' in capsys.readouterr().out
    # The next batch
    plugin.session.post.side_effect = [_response(), _created('Success')]
    assert plugin.batch() == (True, 1)
    assert plugin.db.get_all() == {}


def test_one_failure_does_not_stop_the_others(plugin):
    for path in ('/gone.jpg', PHOTO):
        plugin.db.set(path, 'a')
    plugin.session.post.side_effect = [_response(), _created('Success')]
    assert plugin.batch() == (False, 1)
    assert list(plugin.db.get_all()) == ['/gone.jpg']


def test_dry_run_and_no_session(plugin, monkeypatch):
    plugin.db.set(PHOTO, 'a')
    with monkeypatch.context() as patch:
        patch.setattr(constants, 'dry_run', True)
        assert plugin.batch() == (True, 1)
    assert not plugin.session.post.called
    plugin.session = None
    assert plugin.batch() == (False, 0)
    assert list(plugin.db.get_all()) == [PHOTO]


def test_only_photos_and_videos_are_queued(plugin):
    for extension in ('jpg', 'mov', 'txt', 'm4a'):
        plugin.after('', '', '/a.' + extension, {'extension': extension, 'original_name': 'a'})
    assert list(plugin.db.get_all()) == ['/a.jpg', '/a.mov']


@pytest.mark.skipif(helper.is_windows(), reason='No permissions')
def test_the_login_is_saved_for_the_user_only_and_used_again(tmp_path):
    plugin = googlephotos.GooglePhotos()
    plugin.auth_file, plugin.secrets_file = str(tmp_path / 'auth.json'), 'secrets.json'
    # A file of an older version, all users could read it
    (tmp_path / 'auth.json').write_text('no json')
    os.chmod(plugin.auth_file, 0o644)
    login = mock.Mock(
        token='t', refresh_token='r', id_token=None, scopes=plugin.scopes, token_uri='https://x', client_id='c', client_secret='s')
    with mock.patch.object(googlephotos, 'InstalledAppFlow') as flow:
        flow.from_client_secrets_file.return_value.run_local_server.return_value = login
        plugin.set_session()
        assert stat.S_IMODE(os.stat(plugin.auth_file).st_mode) == 0o600
        assert plugin.session.credentials is login
        plugin.set_session()
        assert flow.from_client_secrets_file.call_count == 1
        assert plugin.session.credentials.refresh_token == 'r'
        assert plugin.session.headers['X-Goog-Upload-Protocol'] == 'raw'


def test_a_failed_login(tmp_path, capsys):
    plugin = googlephotos.GooglePhotos()
    plugin.auth_file, plugin.secrets_file = str(tmp_path / 'auth.json'), str(tmp_path / 'none.json')
    plugin.set_session()
    assert plugin.session is None and not os.path.exists(plugin.auth_file)
    # The user has to know why nothing is uploaded
    assert 'Could not log in' in capsys.readouterr().out
