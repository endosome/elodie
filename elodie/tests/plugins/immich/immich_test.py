# Tests of the Immich plugin against a fake Immich. The tests in
#  immich_integration_test.py run against a real Immich.
import datetime
import itertools
import os
import shutil
import sys
import time
import unittest.mock as mock

import pytest
import requests

sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))))
sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))

import helper
from elodie import constants
from elodie.config import load_config
from elodie.external.pyexiftool import ExifTool
from elodie.filesystem import FileSystem
from elodie.media.photo import Photo
from elodie.media.video import Video
from elodie.plugins.immich import immich as immich_module
from elodie.plugins.immich import regions as regions_module
from elodie.plugins.immich.immich import (
    Immich, ImmichApiClient, ImmichError, get_album_names, merge_states)

EXTERNAL_LIBRARY_PATH = '/external/library'


class FakeImmich(object):
    """In-memory Immich with the methods of ImmichApiClient.

    scan() does what Immich 3.2 does with an external library: a file at a
    new path becomes a new asset, an asset whose file is gone becomes offline
    and is moved to the trash, and it is restored with its albums and
    favorite when its file is back at its path (LibraryService in Immich).
    Like Immich 3.2, search includes offline and trashed assets and the
    assets of partners unless filtered.
    """

    def __init__(self, library, version=(3, 2, 2)):
        self.library = library
        self.version = version
        self.assets = {}  # id -> asset
        self.albums = {}  # id -> {'albumName', 'createdAt', 'assetIds'}
        self.ids = itertools.count(1)
        self.requests = []
        self.fail_album_additions = False
        # Asset IDs which the next album search misses, like Immich does
        #  when assets change while its offset based pages are read
        self.skip_in_album_search = set()
        self.skip_in_search = set()
        self.persons = {}  # lower case name -> person ID
        self.stacks = {}  # stack ID -> {'primary', 'assetIds' (a list)}
        self.person_attributes = {}  # name -> birthDate, isHidden, ...

    def scan(self):
        own = [a for a in self.assets.values() if a['ownerId'] == 'me']
        found = set()
        for dirname, dirnames, filenames in os.walk(self.library):
            for filename in filenames:
                if filename.endswith(('.xmp', '.elodie-inbox')) or filename.startswith('.'):
                    # Sidecars are no assets
                    continue
                relative = os.path.relpath(os.path.join(dirname, filename), self.library)
                path = EXTERNAL_LIBRARY_PATH + '/' + relative.replace(os.sep, '/')
                found.add(path)
                existing = [a for a in own if a['originalPath'] == path]
                if existing:
                    if existing[0]['isOffline']:
                        # Restored with its albums and favorite
                        existing[0]['isOffline'] = False
                        existing[0]['isTrashed'] = False
                else:
                    self.add_asset(path)
        for asset in own:
            if asset['originalPath'] not in found and not asset['isOffline']:
                asset['isOffline'] = True
                asset['isTrashed'] = True

    def add_asset(self, path, owner='me'):
        asset_id = 'asset-%d' % next(self.ids)
        self.assets[asset_id] = {
            'id': asset_id, 'originalPath': path, 'isFavorite': False, 'ownerId': owner,
            'isOffline': False, 'isTrashed': False, 'visibility': 'timeline',
            'createdAt': '2020-01-01T00:00:00.000Z'}
        return self.assets[asset_id]

    # Helpers for the tests
    def asset_for(self, name):
        matches = [a for a in self.assets.values()
                   if not a['isOffline'] and not a['isTrashed'] and a['ownerId'] == 'me' and
                   a['originalPath'].endswith(name)]
        assert len(matches) == 1, (name, matches)
        return matches[0]

    def albums_of(self, name):
        asset_id = self.asset_for(name)['id']
        return sorted(album['albumName'] for album in self.albums.values()
                      if asset_id in album['assetIds'])

    def add_album(self, name, asset_names=(), owner='me'):
        album_id = 'album-%d' % next(self.ids)
        self.albums[album_id] = {
            'albumName': name, 'createdAt': '2026-01-01T00:00:%02d' % len(self.albums),
            'owner': owner, 'assetIds': set(self.asset_for(n)['id'] for n in asset_names)}
        return album_id

    def album_id(self, name):
        return [i for i, a in self.albums.items() if a['albumName'] == name][0]

    # Methods of ImmichApiClient
    def get_version(self):
        return self.version

    def get_my_user_id(self):
        return 'me'

    def get_albums(self, owned=False, asset_id=None):
        self.requests.append('get_albums')
        return [{'id': album_id, 'albumName': a['albumName'], 'createdAt': a['createdAt'],
                 'assetCount': len(a['assetIds']), 'description': a.get('description', ''),
                 'order': a.get('order', 'desc'), 'albumThumbnailAssetId': a.get('cover')}
                for album_id, a in self.albums.items()
                if (not owned or a['owner'] == 'me') and
                (asset_id is None or asset_id in a['assetIds'])]

    def create_album(self, name):
        self.requests.append(('create_album', name))
        if constants.dry_run:
            return {'id': 'dry-run-album-id', 'albumName': name}
        album_id = self.add_album(name)
        return {'id': album_id, 'albumName': name}

    def add_assets_to_album(self, album_id, asset_ids):
        self.requests.append(('add_assets_to_album', album_id, sorted(asset_ids)))
        if self.fail_album_additions:
            raise ImmichError('PUT /albums/%s/assets failed: HTTP 500' % album_id)
        if not constants.dry_run:
            self.albums[album_id]['assetIds'] |= set(asset_ids)
        return set()

    def remove_assets_from_album(self, album_id, asset_ids):
        self.requests.append(('remove_assets_from_album', album_id, sorted(asset_ids)))
        if not constants.dry_run:
            self.albums[album_id]['assetIds'] -= set(asset_ids)
        return set()

    def set_favorite(self, asset_ids, is_favorite):
        self.requests.append(('set_favorite', sorted(asset_ids), is_favorite))
        if not constants.dry_run:
            for asset_id in asset_ids:
                self.assets[asset_id]['isFavorite'] = is_favorite

    def copy_asset(self, source_id, target_id):
        self.requests.append(('copy_asset', source_id, target_id))

    def refresh_metadata(self, asset_ids):
        self.requests.append(('refresh_metadata', sorted(asset_ids)))

    def set_live_photo_video(self, asset_id, video_id):
        self.requests.append(('set_live_photo_video', asset_id, video_id))
        if not constants.dry_run:
            self.assets[asset_id]['livePhotoVideoId'] = video_id

    def find_person(self, name):
        self.requests.append(('find_person', name))
        return self.persons.get(name.lower())

    def create_person(self, name, attributes=None):
        self.requests.append(('create_person', name, attributes))
        self.persons[name.lower()] = 'person-' + name.lower().replace(' ', '-')
        self.person_attributes[name] = {k: v for k, v in (attributes or {}).items() if v is not None}
        return self.persons[name.lower()]

    def paths_cover(self, album):
        return self.assets[album['cover']]['originalPath']

    def get_people(self):
        self.requests.append('get_people')
        return [dict(name=n, **a) for n, a in sorted(self.person_attributes.items())]

    def update_album(self, album_id, **fields):
        self.requests.append(('update_album', album_id, fields))
        album = self.albums[album_id]
        album['description'] = fields.get('description', album.get('description', ''))
        album['order'] = fields.get('order', album.get('order', 'desc'))
        album['cover'] = fields.get('albumThumbnailAssetId', album.get('cover'))

    def create_face(self, asset_id, person_id, box):
        self.requests.append(('create_face', asset_id, person_id, box))
        name = [n for n, i in self.persons.items() if i == person_id][0]
        asset = self.assets[asset_id]
        image_width, image_height, x, y, w, h = box
        asset.setdefault('faces', []).append(
            {'id': 'face-%d' % next(self.ids), 'imageWidth': image_width, 'imageHeight': image_height,
             'boundingBoxX1': x, 'boundingBoxY1': y, 'boundingBoxX2': x + w, 'boundingBoxY2': y + h,
             'person': {'id': person_id, 'name': name.title(), 'isHidden': False}})
        asset['people'] = [dict(f['person']) for f in asset['faces'] if f['person']]

    def name_face(self, face_id, person_id):
        self.requests.append(('name_face', face_id, person_id))
        name = [n for n, i in self.persons.items() if i == person_id][0]
        for asset in self.assets.values():
            for f in asset.get('faces', []):
                if f['id'] == face_id:
                    f['person'] = {'id': person_id, 'name': name.title(), 'isHidden': False}
                    asset['people'] = [dict(x['person']) for x in asset['faces'] if x['person']]

    def get_faces(self, asset_id):
        self.requests.append(('get_faces', asset_id))
        return [dict(f) for f in self.assets[asset_id].get('faces', [])]

    def set_archived(self, asset_ids, archived):
        self.requests.append(('set_archived', sorted(asset_ids), archived))
        if not constants.dry_run:
            for asset_id in asset_ids:
                self.assets[asset_id]['visibility'] = 'archive' if archived else 'timeline'

    def add_stack(self, *names):
        """Stack assets like Immich does, the first one is the primary."""
        stack_id = 'stack-%d' % next(self.ids)
        asset_ids = [self.asset_for(n)['id'] for n in names]
        for stack in self.stacks.values():
            stack['assetIds'] = [i for i in stack['assetIds'] if i not in asset_ids]
        self.stacks[stack_id] = {'primary': asset_ids[0], 'assetIds': asset_ids}
        return stack_id

    def stack_of(self, name):
        asset_id = self.asset_for(name)['id']
        found = [(i, s) for i, s in self.stacks.items() if asset_id in s['assetIds']]
        if not found:
            return None
        stack_id, stack = found[0]
        return stack_id, stack['primary'] == asset_id

    def get_stacks(self):
        self.requests.append('get_stacks')
        return [{'id': i, 'primaryAssetId': s['primary'], 'assets': [{'id': a} for a in s['assetIds']]}
                for i, s in self.stacks.items()]

    def create_stack(self, asset_ids):
        self.requests.append(('create_stack', list(asset_ids)))
        if constants.dry_run:
            return None
        # Stacks whose primary is among the assets are merged into the new one
        ids = list(asset_ids)
        for stack_id, stack in list(self.stacks.items()):
            if stack['primary'] in asset_ids:
                ids += [i for i in stack['assetIds'] if i not in ids]
                del self.stacks[stack_id]
        for stack in self.stacks.values():
            stack['assetIds'] = [i for i in stack['assetIds'] if i not in ids]
        stack_id = 'stack-%d' % next(self.ids)
        self.stacks[stack_id] = {'primary': ids[0], 'assetIds': ids}
        return {'id': stack_id, 'primaryAssetId': ids[0]}

    def search_assets(self, search_filter, with_people=False):
        self.requests.append('search_assets')
        prefix = search_filter['originalPath']['startsWith']
        for asset in sorted(self.assets.values(), key=lambda a: a['id']):
            if not asset['originalPath'].startswith(prefix):
                continue
            if 'isOffline' in search_filter and asset['isOffline'] != search_filter['isOffline']['eq']:
                continue
            if 'trashedAt' in search_filter and asset['isTrashed']:
                continue
            if asset['visibility'] not in search_filter['visibility']['in']:
                continue
            if 'albumIds' in search_filter:
                album_ids = search_filter['albumIds']['any']
                if not any(asset['id'] in self.albums[i]['assetIds'] for i in album_ids):
                    continue
                if asset['id'] in self.skip_in_album_search:
                    self.skip_in_album_search.discard(asset['id'])
                    continue
            elif asset['id'] in self.skip_in_search:
                self.skip_in_search.discard(asset['id'])
                continue
            item = dict(asset)
            if with_people:
                item['people'] = [dict(p) for p in asset.get('people', [])]
            else:
                item.pop('people', None)
            yield item


@pytest.fixture
def library(tmp_path):
    """An Elodie library and a config for the plugin."""
    library = str(tmp_path / 'library')
    os.makedirs(library)
    with open('%s/config.ini' % constants.application_directory(), 'a') as f:
        f.write('\n[PluginImmich]\napi_url=http://immich.test/api\napi_key=key\n'
                'external_library_path=%s\nelodie_library_path=%s\n' % (
                    EXTERNAL_LIBRARY_PATH, library))
    if hasattr(load_config, 'config'):
        del load_config.config
    yield library
    if hasattr(load_config, 'config'):
        del load_config.config


@pytest.fixture
def immich(library):
    return FakeImmich(library)


def create_photo(library, name, album=None, rating=None, fixture='plain.jpg'):
    """Create a photo in the library, in a folder like Elodie would."""
    folder = os.path.join(library, '2015-12-Dec', album or 'Unknown Location')
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    shutil.copyfile(helper.get_file(fixture), path)
    photo = Photo(path)
    photo.set_album(album or '')
    photo.set_rating(rating if rating else '')
    return path


def find_file(library, name):
    # Elodie adds the date to the name when it moves a file
    matches = [os.path.join(d, f) for d, _, files in os.walk(library) for f in files
               if f == name or f.endswith('-' + name)]
    assert len(matches) == 1, (name, matches)
    return matches[0]


def file_state(library, name):
    photo = Photo(find_file(library, name))
    return get_album_names(photo.get_album()), photo.get_rating() == 5


def run_batch(immich):
    plugin = Immich()
    plugin.client = immich
    return plugin.batch()


# Merging the state of the file and Immich
@pytest.mark.parametrize('baseline,file_state,immich_state,expected', [
    # First sync: everything from both sides is kept
    (None, (['A'], False), (['B'], True), (['A', 'B'], True)),
    (None, ([], True), ([], False), ([], True)),
    # Nothing changed
    ((['A'], True), (['A'], True), (['A'], True), (['A'], True)),
    # Changed in Immich
    ((['A'], False), (['A'], False), (['A', 'B'], True), (['A', 'B'], True)),
    ((['A', 'B'], True), (['A', 'B'], True), (['B'], False), (['B'], False)),
    # Changed in the file
    ((['A'], False), (['A', 'C'], True), (['A'], False), (['A', 'C'], True)),
    ((['A', 'B'], True), ([], False), (['A', 'B'], True), ([], False)),
    # Changed on both sides: albums are merged, Immich wins for the favorite
    ((['A', 'B'], False), (['A', 'C'], False), (['B', 'D'], True), (['C', 'D'], True)),
    ((['A'], True), (['A'], False), (['A'], True), (['A'], False)),
    ((['A'], True), (['A'], True), (['A'], False), (['A'], False)),
])
def test_merge_states(baseline, file_state, immich_state, expected):
    def state(value):
        return {'albums': value[0], 'favorite': value[1]}
    merged = merge_states(baseline and state(baseline), state(file_state), state(immich_state))
    assert merged == state(expected), merged

@pytest.mark.parametrize('album,expected', [
    (None, []),
    ('', []),
    ('Trip', ['Trip']),
    ('Trip;Family', ['Family', 'Trip']),
    (' Trip ; ;Family;Trip', ['Family', 'Trip']),
])
def test_get_album_names(album, expected):
    assert get_album_names(album) == expected

@pytest.mark.parametrize('elodie_library_path,immich_path,expected', [
    ('/home/me/photos', '/external/library/2015-12-Dec/a.jpg', '/home/me/photos/2015-12-Dec/a.jpg'),
    ('/home/me/photos/', '/external/library/a b/c;d.jpg', '/home/me/photos/a b/c;d.jpg'),
    # Not in the library
    ('/home/me/photos', '/external/library-other/a.jpg', None),
    ('/home/me/photos', '/upload/a.jpg', None),
    ('/home/me/photos', None, None),
])
def test_to_elodie_path(elodie_library_path, immich_path, expected):
    plugin = Immich.__new__(Immich)
    plugin.external_library_path = Immich._clean_path('/external/library/')
    plugin.elodie_library_path = Immich._clean_path(elodie_library_path)
    assert plugin.to_elodie_path(immich_path) == expected

def test_elodie_library_path_defaults_to_external_library_path(tmp_path):
    library = str(tmp_path)
    with open('%s/config.ini' % constants.application_directory(), 'a') as f:
        f.write('\n[PluginImmich]\napi_url=http://immich.test/api\napi_key=key\n'
                'external_library_path=%s/\n' % library)
    if hasattr(load_config, 'config'):
        del load_config.config
    plugin = Immich()
    del load_config.config

    assert plugin.check_config() == []
    assert plugin.elodie_library_path == library

# Configuration
@pytest.mark.parametrize('config,error', [
    ('', 'api_url is not set in [PluginImmich]'),
    ('api_url=http://immich.test/api\nexternal_library_path=/external/library\n', 'api_key is not set in [PluginImmich]'),
    ('api_url=http://immich.test/api\napi_key=key\n', 'external_library_path is not set in [PluginImmich]'),
    ('api_url=http://immich.test/api\napi_key=key\nexternal_library_path=/external/library\n'
     'elodie_library_path=/does/not/exist\n', 'The Elodie library /does/not/exist does not exist'),
    ('api_url=http://immich.test/api\napi_key=key\nexternal_library_path=/external/library\n'
     'elodie_library_path={library}\ntimeout=soon\n', 'timeout must be a number of seconds'),
    ('api_url=http://immich.test/api\napi_key=key\nexternal_library_path=/external/library\n'
     'elodie_library_path={library}\nmax_writes_per_run=-1\n', 'max_writes_per_run must be a number, 0 for no limit'),
])
def test_batch_with_invalid_config(tmp_path, config, error):
    with open('%s/config.ini' % constants.application_directory(), 'a') as f:
        f.write('\n[PluginImmich]\n' + config.format(library=tmp_path))
    if hasattr(load_config, 'config'):
        del load_config.config

    with mock.patch.object(Immich, 'display') as display, \
            mock.patch('requests.Session.request') as request:
        plugin = Immich()
        result = plugin.batch()
    del load_config.config

    assert result == (False, 0)
    assert mock.call(error) in display.call_args_list, display.call_args_list
    assert request.call_count == 0

def test_config_section_from_the_readme_is_used(library):
    readme = os.path.join(os.path.dirname(immich_module.__file__), 'Readme.md')
    with open(readme) as f:
        assert '[PluginImmich]' in f.read()

def test_batch_requires_immich_3_2(library, immich):
    immich.version = (3, 1, 9)
    with mock.patch.object(Immich, 'display') as display:
        result = run_batch(immich)

    assert result == (False, 0)
    assert mock.call('Immich 3.1.9 is not supported, 3.2 or later is required') in display.call_args_list
    assert immich.requests == []

def test_batch_when_immich_is_not_reachable(library):
    plugin = Immich()
    plugin.client = mock.Mock(get_version=mock.Mock(side_effect=ImmichError('GET /server/version failed: refused')))
    with mock.patch.object(Immich, 'display') as display:
        result = plugin.batch()

    assert result == (False, 0)
    assert 'Could not connect to Immich' in display.call_args_list[0][0][0]

# Syncing
def test_first_sync_adds_albums_and_favorites_of_files_to_immich(library, immich):
    create_photo(library, 'a.jpg', album='Summer;Family', rating=5)
    create_photo(library, 'b.jpg', album='Summer')
    create_photo(library, 'c.jpg')
    immich.scan()

    result = run_batch(immich)

    assert result == (True, 2), result
    assert immich.albums_of('a.jpg') == ['Family', 'Summer']
    assert immich.albums_of('b.jpg') == ['Summer']
    assert immich.albums_of('c.jpg') == []
    assert [immich.asset_for(n)['isFavorite'] for n in ('a.jpg', 'b.jpg', 'c.jpg')] == [True, False, False]
    # One album is created once for all its assets
    assert [r for r in immich.requests if r[0] == 'create_album'] == [('create_album', 'Family'), ('create_album', 'Summer')]

def test_first_sync_keeps_albums_and_favorites_of_immich(library, immich):
    create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    immich.add_album('Trip', ['a.jpg'])
    immich.asset_for('a.jpg')['isFavorite'] = True

    run_batch(immich)
    immich.scan()
    run_batch(immich)

    assert file_state(library, 'a.jpg') == (['Summer', 'Trip'], True)
    assert immich.albums_of('a.jpg') == ['Summer', 'Trip']
    assert immich.asset_for('a.jpg')['isFavorite'] is True

def test_album_added_in_immich_is_written_to_the_file_which_is_moved(library, immich):
    path = create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    run_batch(immich)
    immich.albums[immich.add_album('Trip')]['assetIds'].add(immich.asset_for('a.jpg')['id'])

    result = run_batch(immich)

    new_path = find_file(library, 'a.jpg')
    assert result == (True, 1), result
    assert file_state(library, 'a.jpg') == (['Summer', 'Trip'], False)
    assert not os.path.exists(path)
    assert os.path.basename(os.path.dirname(new_path)) == 'Summer;Trip', new_path

def test_moved_file_gets_its_albums_and_favorite_back_in_immich(library, immich):
    create_photo(library, 'a.jpg', album='Summer', rating=5)
    immich.scan()
    run_batch(immich)
    immich.albums[immich.add_album('Trip')]['assetIds'].add(immich.asset_for('a.jpg')['id'])
    run_batch(immich)
    old_asset_id = [a['id'] for a in immich.assets.values() if a['originalPath'].endswith('a.jpg')][0]

    # Immich sees the moved file as a new asset
    immich.scan()
    run_batch(immich)

    new_asset = immich.asset_for('a.jpg')
    assert new_asset['id'] != old_asset_id
    assert immich.albums_of('a.jpg') == ['Summer', 'Trip']
    assert new_asset['isFavorite'] is True

def test_album_removed_in_immich_is_removed_from_the_file(library, immich):
    # The album is also in XMP:Album which Elodie reads when XMP-xmpDM:Album is empty
    path = os.path.join(library, '2015-12-Dec', 'Test Album', 'a.jpg')
    os.makedirs(os.path.dirname(path))
    shutil.copyfile(helper.get_file('with-album.jpg'), path)
    immich.scan()
    run_batch(immich)
    assert immich.albums_of('a.jpg') == ['Test Album']

    immich.albums[immich.album_id('Test Album')]['assetIds'].clear()
    run_batch(immich)

    assert file_state(library, 'a.jpg')[0] == []
    assert os.path.basename(os.path.dirname(find_file(library, 'a.jpg'))) == 'Unknown Location'

def test_favorite_changed_in_immich_is_written_to_the_file(library, immich):
    path = create_photo(library, 'a.jpg')
    create_photo(library, 'b.jpg', rating=5)
    immich.scan()
    run_batch(immich)
    immich.asset_for('a.jpg')['isFavorite'] = True
    immich.asset_for('b.jpg')['isFavorite'] = False

    result = run_batch(immich)

    assert result == (True, 2), result
    assert file_state(library, 'a.jpg') == ([], True)
    assert file_state(library, 'b.jpg') == ([], False)
    # A favorite does not move the file
    assert find_file(library, 'a.jpg') == path

def test_changes_in_the_file_are_applied_in_immich(library, immich):
    create_photo(library, 'a.jpg', album='Summer')
    create_photo(library, 'b.jpg', album='Summer', rating=5)
    immich.scan()
    run_batch(immich)
    # i.e. with exiftool or another program, without moving the file
    photo = Photo(find_file(library, 'a.jpg'))
    photo.set_album('Summer;Trip')
    photo.set_rating(5)
    Photo(find_file(library, 'b.jpg')).set_album('')
    Photo(find_file(library, 'b.jpg')).set_rating('')

    run_batch(immich)

    assert immich.albums_of('a.jpg') == ['Summer', 'Trip']
    assert immich.asset_for('a.jpg')['isFavorite'] is True
    assert immich.albums_of('b.jpg') == []
    assert immich.asset_for('b.jpg')['isFavorite'] is False

def test_changes_on_both_sides_are_merged(library, immich):
    create_photo(library, 'a.jpg', album='A;B', rating=5)
    immich.scan()
    run_batch(immich)
    Photo(find_file(library, 'a.jpg')).set_album('A;C')
    Photo(find_file(library, 'a.jpg')).set_rating('')
    immich.albums[immich.album_id('A')]['assetIds'].clear()
    immich.albums[immich.add_album('D')]['assetIds'].add(immich.asset_for('a.jpg')['id'])

    run_batch(immich)
    immich.scan()
    run_batch(immich)

    # A was removed in Immich, B in the file, C and D were added. The
    #  favorite was only removed in the file.
    assert file_state(library, 'a.jpg') == (['C', 'D'], False)
    assert immich.albums_of('a.jpg') == ['C', 'D']
    assert immich.asset_for('a.jpg')['isFavorite'] is False

def test_nothing_changes_when_both_sides_agree(library, immich):
    create_photo(library, 'a.jpg', album='Summer', rating=5)
    immich.scan()
    run_batch(immich)
    immich.requests = []

    result = run_batch(immich)

    assert result == (True, 0), result
    assert [r for r in immich.requests if r not in ('get_albums', 'search_assets')] == []

def test_unchanged_files_are_not_read_again(library, immich):
    # Reading metadata is slow, a large library must not be read every run
    for i in range(3):
        create_photo(library, '%d.jpg' % i, album='Summer')
    immich.scan()
    run_batch(immich)

    with mock.patch('elodie.plugins.immich.immich.Base.get_class_by_file',
                    wraps=immich_module.Base.get_class_by_file) as get_class_by_file:
        run_batch(immich)
        Photo(find_file(library, '1.jpg')).set_rating(5)
        run_batch(immich)

    assert get_class_by_file.call_count == 1, get_class_by_file.call_args_list
    assert immich.asset_for('1.jpg')['isFavorite'] is True

def test_failed_change_in_immich_is_retried_and_not_taken_for_a_removal(library, immich):
    # If the state was saved although adding to the album failed, the next
    #  run would take the missing album for one removed in Immich and remove
    #  it from the file.
    create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    immich.fail_album_additions = True
    with mock.patch.object(Immich, 'display'):
        result = run_batch(immich)
    assert result[0] is False

    immich.fail_album_additions = False
    result = run_batch(immich)

    assert result[0] is True
    assert file_state(library, 'a.jpg') == (['Summer'], False)
    assert immich.albums_of('a.jpg') == ['Summer']

def test_one_failing_file_does_not_stop_the_sync(library, immich):
    create_photo(library, 'a.jpg', album='A')
    create_photo(library, 'b.jpg', album='B')
    immich.scan()
    read = immich_module.Sync.read_file_state

    def fail_for_a(self, media):
        if media.source.endswith('a.jpg'):
            raise OSError('Permission denied')
        return read(self, media)

    with mock.patch.object(immich_module.Sync, 'read_file_state', fail_for_a), \
            mock.patch.object(Immich, 'display') as display:
        result = run_batch(immich)

    assert result == (False, 1), result
    assert immich.albums_of('b.jpg') == ['B']
    assert any('Could not sync' in c[0][0] and 'a.jpg' in c[0][0] for c in display.call_args_list)

def test_files_which_do_not_exist_are_skipped(library, immich):
    create_photo(library, 'a.jpg', album='A')
    immich.scan()
    # Moved by Elodie, Immich did not scan the library yet
    os.remove(find_file(library, 'a.jpg'))
    # Not in the library
    immich.assets['upload'] = {'id': 'upload', 'originalPath': '/upload/b.jpg', 'isFavorite': True,
                               'isOffline': False, 'visibility': 'timeline'}

    result = run_batch(immich)

    assert result == (True, 0), result
    assert [r for r in immich.requests if r[0] in ('create_album', 'set_favorite')] == []

def test_hidden_and_offline_assets_are_not_synced(library, immich):
    create_photo(library, 'a.jpg', album='A')
    create_photo(library, 'b.jpg', album='B')
    immich.scan()
    # i.e. the video of a Live Photo which Immich shows with the photo
    immich.asset_for('a.jpg')['visibility'] = 'hidden'
    immich.asset_for('b.jpg')['isOffline'] = True

    run_batch(immich)

    assert [r for r in immich.requests if r[0] == 'create_album'] == []

def test_album_names_which_cannot_be_stored_are_not_synced(library, immich):
    create_photo(library, 'a.jpg')
    immich.scan()
    immich.add_album('Rock;Roll', ['a.jpg'])

    with mock.patch.object(Immich, 'display') as display:
        run_batch(immich)

    assert file_state(library, 'a.jpg') == ([], False)
    assert mock.call('Album "Rock;Roll" is not synced, its name cannot be stored in a file') in display.call_args_list

def test_assets_are_added_to_the_oldest_album_of_a_name(library, immich):
    create_photo(library, 'a.jpg', album='Trip')
    immich.scan()
    first = immich.add_album('Trip')
    second = immich.add_album('Trip')

    run_batch(immich)

    assert immich.albums[first]['assetIds'] == {immich.asset_for('a.jpg')['id']}
    assert immich.albums[second]['assetIds'] == set()

def test_dry_run_changes_nothing(library, immich):
    path = create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    immich.add_album('Trip', ['a.jpg'])
    immich.asset_for('a.jpg')['isFavorite'] = True

    with mock.patch('elodie.constants.dry_run', True), \
            mock.patch('builtins.print') as mock_print:
        result = run_batch(immich)
    plugin = Immich()

    assert result[0] is True
    assert find_file(library, 'a.jpg') == path
    assert file_state(library, 'a.jpg') == (['Summer'], False)
    assert immich.albums_of('a.jpg') == ['Trip']
    assert plugin.load_state() == {}
    assert any('Would set albums' in str(c) for c in mock_print.call_args_list), mock_print.call_args_list

def test_state_of_earlier_versions_is_removed(library, immich):
    create_photo(library, 'a.jpg')
    immich.scan()
    plugin = Immich()
    plugin.db.set('bootstrap_completed', True)
    plugin.db.set('file_moves', {'x': {}})

    run_batch(immich)

    assert plugin.db.get('bootstrap_completed') is None
    assert plugin.db.get('file_moves') is None
    assert list(plugin.load_state()) == [immich.asset_for('a.jpg')['id']]

def test_state_of_assets_which_are_gone_is_removed(library, immich):
    create_photo(library, 'a.jpg')
    create_photo(library, 'b.jpg')
    immich.scan()
    run_batch(immich)
    a, b = immich.asset_for('a.jpg')['id'], immich.asset_for('b.jpg')['id']
    os.remove(find_file(library, 'b.jpg'))
    immich.scan()

    # Offline, Immich can restore it until it is removed from the trash
    run_batch(immich)
    offline = sorted(Immich().load_state())
    del immich.assets[b]
    # Kept for a while, a search can miss an asset when Immich changes
    #  while it is read
    run_batch(immich)
    missing = sorted(Immich().load_state())
    with mock.patch('time.time', return_value=time.time() + 61 * 24 * 3600):
        run_batch(immich)

    assert offline == missing == sorted([a, b])
    assert list(Immich().load_state()) == [a]

# The API client
def response(status, json_body=None, headers=None):
    r = requests.Response()
    r.status_code = status
    r._content = b'' if json_body is None else __import__('json').dumps(json_body).encode()
    r.headers.update(headers or {})
    return r

@mock.patch('time.sleep')
def test_client_retries_when_immich_is_busy(sleep):
    client = ImmichApiClient('http://immich.test/api/', 'key')
    responses = [response(429, headers={'Retry-After': '7'}), response(503), response(200, {'major': 3, 'minor': 2, 'patch': 2})]
    with mock.patch.object(client.session, 'request', side_effect=responses) as request:
        version = client.get_version()

    assert version == (3, 2, 2)
    assert request.call_args_list[0] == mock.call('GET', 'http://immich.test/api/server/version', timeout=30)
    assert [c[0][0] for c in sleep.call_args_list] == [7.0, 2.0]

@mock.patch('time.sleep')
def test_client_retries_on_connection_errors_and_gives_up(sleep):
    client = ImmichApiClient('http://immich.test/api', 'key', retries=2)
    with mock.patch.object(client.session, 'request', side_effect=requests.ConnectionError('refused')) as request:
        with pytest.raises(ImmichError, match='GET /albums failed: refused'):
            client.get_albums()

    assert request.call_count == 3

@mock.patch('time.sleep')
def test_client_does_not_retry_client_errors_or_creating_albums(sleep):
    client = ImmichApiClient('http://immich.test/api', 'key')
    with mock.patch.object(client.session, 'request', return_value=response(401, {'message': 'Invalid API key'})) as request:
        with pytest.raises(ImmichError, match='HTTP 401'):
            client.get_albums()
    assert request.call_count == 1

    with mock.patch.object(client.session, 'request', side_effect=requests.Timeout('timed out')) as request:
        with pytest.raises(ImmichError):
            client.create_album('Trip')
    # A request which timed out may have created the album
    assert request.call_count == 1

def test_client_names_a_face_with_the_person_in_the_path():
    # Immich's PUT /faces/{id} takes the person in the path and the face in
    #  the body; the other way round it answers 400.
    client = ImmichApiClient('http://immich.test/api', 'key')
    with mock.patch.object(client.session, 'request', return_value=response(200, {'id': 'person-1'})) as request:
        client.name_face('face-1', 'person-1')

    assert request.call_args[0][:2] == ('PUT', 'http://immich.test/api/faces/person-1')
    assert request.call_args[1]['json'] == {'id': 'face-1'}

def test_client_sends_the_api_key():
    client = ImmichApiClient('http://immich.test/api', 'secret')
    assert client.session.headers['x-api-key'] == 'secret'

def test_client_search_follows_the_cursor():
    client = ImmichApiClient('http://immich.test/api', 'key')
    pages = [
        response(200, {'assets': {'items': [{'id': '1'}, {'id': '2'}], 'nextCursor': 'abc'}}),
        response(200, {'assets': {'items': [{'id': '3'}], 'nextCursor': None}}),
    ]
    with mock.patch.object(client.session, 'request', side_effect=pages) as request:
        assets = list(client.search_assets({'isFavorite': {'eq': True}}))

    assert [a['id'] for a in assets] == ['1', '2', '3']
    payloads = [c[1]['json'] for c in request.call_args_list]
    assert payloads[0] == {'filter': {'isFavorite': {'eq': True}}, 'size': 1000}
    assert payloads[1]['cursor'] == 'abc'

def test_client_album_changes_return_failed_assets():
    client = ImmichApiClient('http://immich.test/api', 'key')
    results = response(200, [
        {'id': '1', 'success': True},
        {'id': '2', 'success': False, 'error': 'duplicate'},
        {'id': '3', 'success': False, 'error': 'no_permission'},
    ])
    with mock.patch.object(client.session, 'request', return_value=results) as request:
        failed = client.add_assets_to_album('album', ['3', '1', '2'])

    assert failed == {'3'}
    assert request.call_args[0][:2] == ('PUT', 'http://immich.test/api/albums/album/assets')
    assert request.call_args[1]['json'] == {'ids': ['1', '2', '3']}

def test_client_changes_many_assets_in_chunks():
    client = ImmichApiClient('http://immich.test/api', 'key')
    asset_ids = ['%04d' % i for i in range(1200)]
    with mock.patch.object(client.session, 'request', return_value=response(204)) as request:
        client.set_favorite(asset_ids, True)

    assert [len(c[1]['json']['ids']) for c in request.call_args_list] == [500, 500, 200]
    assert all(c[1]['json']['isFavorite'] is True for c in request.call_args_list)

@mock.patch('elodie.constants.dry_run', True)
@mock.patch('builtins.print')
def test_client_dry_run_changes_nothing(mock_print):
    client = ImmichApiClient('http://immich.test/api', 'key')
    with mock.patch.object(client.session, 'request') as request:
        album = client.create_album('Trip')
        client.add_assets_to_album('album123', ['1', '2', '3'])
        client.remove_assets_from_album('album123', ['1'])
        client.set_favorite(['1', '2'], True)
        stack = client.create_stack(['1', '2'])

    assert request.call_count == 0
    assert stack is None
    assert album == {'id': 'dry-run-album-id', 'albumName': 'Trip'}
    assert [c[0][0] for c in mock_print.call_args_list] == [
        '[DRY-RUN][Immich] Would create album: Trip',
        '[DRY-RUN][Immich] Would add 3 assets to album album123',
        '[DRY-RUN][Immich] Would remove 1 assets from album album123',
        '[DRY-RUN][Immich] Would set favorite to True for 2 assets',
        '[DRY-RUN][Immich] Would stack 2 assets',
    ]

def test_client_stacks_with_the_primary_first_and_reads_the_stacks():
    client = ImmichApiClient('http://immich.test/api', 'key')
    with mock.patch.object(client.session, 'request', side_effect=requests.Timeout('timed out')) as request:
        with pytest.raises(ImmichError):
            client.create_stack(['2', '1'])
    # Not repeated, a request which timed out may have created the stack
    assert request.call_count == 1
    assert request.call_args[0][:2] == ('POST', 'http://immich.test/api/stacks')
    assert request.call_args[1]['json'] == {'assetIds': ['2', '1']}

    stacks = [{'id': 's', 'primaryAssetId': '1', 'assets': [{'id': '1'}, {'id': '2'}]}]
    with mock.patch.object(client.session, 'request', return_value=response(200, stacks)) as request:
        assert client.get_stacks() == stacks
    assert request.call_args[0][:2] == ('GET', 'http://immich.test/api/stacks')

def test_album_change_in_folders_without_albums(library, immich):
    # When the folders do not include the album the file is not moved,
    #  Elodie reports the same path which is not an error.
    with open('%s/config.ini' % constants.application_directory(), 'a') as f:
        f.write('\n[Directory]\ndate=%Y-%m\nfull_path=%date\n')
    if hasattr(load_config, 'config'):
        del load_config.config
    # Imported by Elodie so it is where Elodie puts it
    source = os.path.join(os.path.dirname(library), 'a.jpg')
    shutil.copyfile(helper.get_file('plain.jpg'), source)
    Photo(source).set_rating('')
    path = FileSystem().process_file(source, library, Photo(source))
    assert os.path.dirname(path) == os.path.join(library, '2015-12'), path
    immich.scan()
    run_batch(immich)
    immich.add_album('Trip', ['a.jpg'])

    with mock.patch.object(Immich, 'display') as display:
        result = run_batch(immich)
        second = run_batch(immich)

    assert result == (True, 1), display.call_args_list
    assert find_file(library, 'a.jpg') == path
    assert file_state(library, 'a.jpg') == (['Trip'], False)
    assert second == (True, 0), display.call_args_list

def test_album_removed_from_all_albums_with_its_name(library, immich):
    create_photo(library, 'a.jpg', album='Trip')
    immich.scan()
    first = immich.add_album('Trip')
    second = immich.add_album('Trip', ['a.jpg'])
    run_batch(immich)
    immich.albums[first]['assetIds'].add(immich.asset_for('a.jpg')['id'])
    # Removed in the file, i.e. with elodie.py update
    Photo(find_file(library, 'a.jpg')).set_album('')

    run_batch(immich)
    immich.scan()
    result = run_batch(immich)

    assert immich.albums[first]['assetIds'] == set()
    assert immich.albums[second]['assetIds'] == set()
    assert file_state(library, 'a.jpg') == ([], False)
    assert result == (True, 0), result

def test_unexpected_errors_fail_the_batch_with_a_message(library, immich):
    create_photo(library, 'a.jpg')
    immich.scan()
    immich.get_albums = mock.Mock(side_effect=KeyError('albumName'))

    with mock.patch.object(Immich, 'display') as display:
        result = run_batch(immich)

    assert result == (False, 0)
    assert "Immich sync failed: 'albumName'" in [c[0][0] for c in display.call_args_list]

@pytest.mark.parametrize('status,body', [
    # The web app of Immich answers requests for JSON with 406, others with
    #  its HTML
    (406, b'{"message":"The route /server/version was requested as application/json, but only returns text/html"}'),
    (200, b'<!doctype html><html></html>'),
])
def test_client_reports_an_api_url_without_api(status, body):
    client = ImmichApiClient('http://immich.test', 'key')
    web_app = requests.Response()
    web_app.status_code = status
    web_app._content = body
    with mock.patch.object(client.session, 'request', return_value=web_app) as request:
        with pytest.raises(ImmichError, match='not a response of the Immich API, api_url must end with /api'):
            client.get_version()
    assert request.call_count == 1

def create_file(library, name, fixture, album='', rating=''):
    """Import a file into the library with Elodie, so it has the path Elodie
    gives it."""
    source = os.path.join(os.path.dirname(library), name)
    shutil.copyfile(helper.get_file(fixture), source)
    media = Video(source) if name.endswith(('.mov', '.webm')) else Photo(source)
    media.set_album(album)
    media.set_rating(rating)
    media = Video(source) if name.endswith(('.mov', '.webm')) else Photo(source)
    return FileSystem().process_file(source, library, media, move=True)

def test_videos_are_synced(library, immich):
    path = create_file(library, 'clip.mov', 'video.mov')
    immich.scan()
    run_batch(immich)
    immich.add_album('Trip', ['clip.mov'])
    immich.asset_for('clip.mov')['isFavorite'] = True

    result = run_batch(immich)

    video = Video(find_file(library, 'clip.mov'))
    assert result == (True, 1), result
    assert (video.get_album(), video.get_rating()) == ('Trip', 5)
    assert not os.path.exists(path)

def test_files_which_cannot_store_albums_keep_them_in_immich(library, immich):
    # ExifTool cannot write to WebM files. If the plugin took the album for
    #  stored, it would remove it from Immich once the file changes.
    path = create_file(library, 'clip.webm', 'video.webm')
    immich.scan()
    run_batch(immich)
    immich.add_album('Trip', ['clip.webm'])
    immich.asset_for('clip.webm')['isFavorite'] = True

    with mock.patch.object(Immich, 'display') as display:
        result = run_batch(immich)
    messages = [c[0][0] for c in display.call_args_list]
    # The file changes, i.e. it was copied back from a backup
    os.utime(path, (0, 0))
    with mock.patch.object(Immich, 'display') as display:
        second = run_batch(immich)
        third = run_batch(immich)

    assert result == (True, 0), messages
    assert 'Albums and favorites cannot be stored in %s, they are kept in Immich only' % path in messages
    assert find_file(library, 'clip.webm') == path
    assert immich.albums_of('clip.webm') == ['Trip']
    assert immich.asset_for('clip.webm')['isFavorite'] is True
    assert second == third == (True, 0), display.call_args_list

@pytest.mark.parametrize('name', ['../../escape', '..', 'Trips/2024', 'Trips\\2024', ''])
def test_album_names_which_are_no_folder_name_are_not_synced(library, immich, name):
    # The album of a file is part of its folder, Elodie uses it as it is
    path = create_photo(library, 'a.jpg')
    immich.scan()
    immich.add_album(name, ['a.jpg'])

    with mock.patch.object(Immich, 'display') as display:
        result = run_batch(immich)

    assert result == (True, 0), display.call_args_list
    assert find_file(library, 'a.jpg') == path
    assert file_state(library, 'a.jpg') == ([], False)
    assert mock.call('Album "%s" is not synced, its name cannot be stored in a file' % name) in display.call_args_list

def test_album_names_of_files_which_are_no_folder_name_stay_as_they_are(library, immich):
    # i.e. set with elodie.py update --album "2024/Trips"
    path = create_photo(library, 'a.jpg', album='Summer')
    Photo(path).set_album('2024/Trips;Summer')
    immich.scan()
    run_batch(immich)
    immich.add_album('Family', ['a.jpg'])

    with mock.patch.object(Immich, 'display'):
        run_batch(immich)
        immich.scan()
        run_batch(immich)
        result = run_batch(immich)

    assert result == (True, 0), result
    assert get_album_names(Photo(find_file(library, 'a.jpg')).get_album()) == ['2024/Trips', 'Family', 'Summer']
    assert immich.albums_of('a.jpg') == ['Family', 'Summer']

def test_unreadable_state_is_moved_aside_and_rebuilt(library, immich):
    # i.e. cut off by a crash. The first sync keeps everything of both sides
    #  so nothing is lost when it starts over.
    create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    run_batch(immich)
    plugin = Immich()
    with open(plugin.db.db_file) as f:
        content = f.read()
    with open(plugin.db.db_file, 'w') as f:
        f.write(content[:len(content) // 2])
    immich.add_album('Trip', ['a.jpg'])

    with mock.patch.object(Immich, 'display') as display:
        result = run_batch(immich)
        second = run_batch(immich)

    messages = [c[0][0] for c in display.call_args_list]
    assert result[0] is True, messages
    assert any('could not be read, it was moved to %s.corrupt' % plugin.db.db_file in m for m in messages), messages
    assert os.path.isfile(plugin.db.db_file + '.corrupt')
    assert file_state(library, 'a.jpg') == (['Summer', 'Trip'], False)
    assert second[0] is True, messages

def test_two_runs_at_the_same_time_are_not_possible(library, immich):
    # i.e. a long first run and the next run started by cron
    create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    first = Immich()
    first.client = immich
    lock = first.lock()
    assert lock is not None

    with mock.patch.object(Immich, 'display') as display:
        result = run_batch(immich)
    requests_while_locked = list(immich.requests)
    lock.close()
    after = run_batch(immich)

    assert result == (False, 0)
    assert mock.call('Another sync with Immich is running') in display.call_args_list
    assert requests_while_locked == []
    assert after == (True, 1), after

def test_restored_asset_does_not_bring_back_what_was_removed(library, immich):
    # Immich restores an offline asset with its albums when its file is back
    #  at its path, i.e. when an album is added and removed again.
    create_file(library, 'a.jpg', 'plain.jpg', album='Summer')
    immich.scan()
    run_batch(immich)
    first = immich.asset_for('a.jpg')
    immich.albums[immich.add_album('Trip')]['assetIds'].add(first['id'])
    run_batch(immich)
    immich.scan()
    run_batch(immich)
    # Trip removed from the new asset, the file goes back to Summer/
    immich.albums[immich.album_id('Trip')]['assetIds'].discard(immich.asset_for('a.jpg')['id'])
    run_batch(immich)

    immich.scan()
    assert immich.asset_for('a.jpg')['id'] == first['id']
    assert immich.albums_of('a.jpg') == ['Summer', 'Trip']
    run_batch(immich)
    immich.scan()
    result = run_batch(immich)

    assert result == (True, 0), result
    assert file_state(library, 'a.jpg') == (['Summer'], False)
    assert immich.albums_of('a.jpg') == ['Summer']

def test_restored_asset_does_not_bring_back_a_removed_favorite(library, immich):
    create_file(library, 'a.jpg', 'plain.jpg', album='Summer', rating=5)
    immich.scan()
    run_batch(immich)
    first = immich.asset_for('a.jpg')
    immich.albums[immich.add_album('Trip')]['assetIds'].add(first['id'])
    run_batch(immich)
    immich.scan()
    run_batch(immich)
    second = immich.asset_for('a.jpg')
    second['isFavorite'] = False
    immich.albums[immich.album_id('Trip')]['assetIds'].discard(second['id'])
    run_batch(immich)
    immich.scan()
    run_batch(immich)

    assert immich.asset_for('a.jpg')['id'] == first['id']
    assert file_state(library, 'a.jpg') == (['Summer'], False)
    assert immich.asset_for('a.jpg')['isFavorite'] is False

def test_trashed_assets_are_not_synced(library, immich):
    path = create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    run_batch(immich)
    asset = immich.asset_for('a.jpg')
    asset['isTrashed'] = True
    immich.albums[immich.add_album('Trip')]['assetIds'].add(asset['id'])

    result = run_batch(immich)

    assert result == (True, 0), result
    assert find_file(library, 'a.jpg') == path
    assert file_state(library, 'a.jpg') == (['Summer'], False)
    # Restored from the trash it is synced again
    asset['isTrashed'] = False
    run_batch(immich)
    assert file_state(library, 'a.jpg') == (['Summer', 'Trip'], False)

def test_assets_of_partners_are_not_synced(library, immich):
    # i.e. a partner with an external library of the same folder
    path = create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    theirs = immich.add_asset(immich.asset_for('a.jpg')['originalPath'], owner='partner')
    theirs['isFavorite'] = True
    immich.albums[immich.add_album('Theirs')]['assetIds'].add(theirs['id'])

    run_batch(immich)
    result = run_batch(immich)

    assert result == (True, 0), result
    assert find_file(library, 'a.jpg') == path
    assert file_state(library, 'a.jpg') == (['Summer'], False)
    assert theirs['isFavorite'] is True
    assert not any(theirs['id'] in str(r) for r in immich.requests)

def test_albums_shared_by_other_users_are_not_synced(library, immich):
    # Albums of others must not change or move the files of the user, i.e.
    #  an album which a partner shares with the user and contains their photo
    path = create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    theirs = immich.add_album('Summer', ['a.jpg'], owner='partner')
    immich.add_album('Theirs', ['a.jpg'], owner='partner')

    run_batch(immich)
    immich.albums[theirs]['assetIds'].clear()
    result = run_batch(immich)

    assert result == (True, 0), result
    assert find_file(library, 'a.jpg') == path
    assert file_state(library, 'a.jpg') == (['Summer'], False)
    # The album of the file is an own album, the ones of the partner stay
    asset_id = immich.asset_for('a.jpg')['id']
    own = [a['albumName'] for a in immich.albums.values() if a['owner'] == 'me' and asset_id in a['assetIds']]
    assert own == ['Summer'], own
    assert immich.albums[theirs]['assetIds'] == set()
    assert immich.albums_of('a.jpg') == ['Summer', 'Theirs']

def test_album_missing_from_a_page_of_the_search_is_not_removed(library, immich):
    # Immich pages search results by offset, when assets change while they
    #  are read one can be missing. That is no removal.
    path = create_photo(library, 'a.jpg', album='Summer')
    immich.scan()
    run_batch(immich)
    immich.skip_in_album_search.add(immich.asset_for('a.jpg')['id'])

    result = run_batch(immich)

    assert result == (True, 0), result
    assert find_file(library, 'a.jpg') == path
    assert file_state(library, 'a.jpg') == (['Summer'], False)

def test_asset_missing_from_a_page_of_the_search_keeps_its_state(library, immich):
    create_file(library, 'a.jpg', 'plain.jpg', album='Summer')
    immich.scan()
    run_batch(immich)
    asset = immich.asset_for('a.jpg')
    immich.skip_in_search.add(asset['id'])
    run_batch(immich)
    # A removal in Immich is still recognized as one
    immich.albums[immich.album_id('Summer')]['assetIds'].discard(asset['id'])

    run_batch(immich)

    assert file_state(library, 'a.jpg') == ([], False)

def _create_live_photo(library):
    # Like Elodie imports it: the video next to the photo with its name
    folder = os.path.join(library, '2019-05-May', 'Unknown Location')
    os.makedirs(folder)
    photo, video = helper.create_live_photo(folder, name='2019-05-26_10-33-20-img_1234', photo_extension='heic',
                                            video_extension='mov')
    return photo, video

def test_live_photo_video_gets_the_albums_and_favorite_of_its_photo_and_moves_with_it(library, immich):
    # gh-474: Immich shows the video with the photo and hides it, it was
    #  left behind without the album when the photo moved to the album folder
    photo, video = _create_live_photo(library)
    immich.scan()
    immich.asset_for('img_1234.mov')['visibility'] = 'hidden'
    run_batch(immich)
    immich.albums[immich.add_album('Trip')]['assetIds'].add(immich.asset_for('img_1234.heic')['id'])
    immich.asset_for('img_1234.heic')['isFavorite'] = True

    result = run_batch(immich)
    new_photo = find_file(library, 'img_1234.heic')
    new_video = find_file(library, 'img_1234.mov')
    video_media = Video(new_video)

    assert result == (True, 1), result
    assert os.path.basename(os.path.dirname(new_photo)) == 'Trip', new_photo
    assert os.path.splitext(new_video)[0] == os.path.splitext(new_photo)[0], (new_photo, new_video)
    assert not os.path.exists(video)
    assert get_album_names(video_media.get_album()) == ['Trip']
    assert video_media.get_rating() == 5

def test_live_photo_video_gets_the_favorite_of_its_photo(library, immich):
    # Without an album change the photo does not move, the video neither
    photo, video = _create_live_photo(library)
    immich.scan()
    immich.asset_for('img_1234.mov')['visibility'] = 'hidden'
    run_batch(immich)
    immich.asset_for('img_1234.heic')['isFavorite'] = True

    run_batch(immich)

    assert os.path.exists(video)
    assert Video(video).get_rating() == 5

def _linked_live_photo(immich, library, folder):
    """A Live Photo in a folder whose photo Immich links to its video."""
    path = os.path.join(library, '2019-05-May', folder)
    os.makedirs(path, exist_ok=True)
    photo, video = helper.create_live_photo(path, name='2019-05-26_10-33-20-img_1234', photo_extension='heic',
                                            video_extension='mov')
    immich.scan()
    video_asset = [a for a in immich.assets.values() if a['originalPath'].endswith(folder + '/2019-05-26_10-33-20-img_1234.mov')][0]
    photo_asset = [a for a in immich.assets.values() if a['originalPath'].endswith(folder + '/2019-05-26_10-33-20-img_1234.heic')][0]
    video_asset['visibility'] = 'hidden'
    photo_asset['livePhotoVideoId'] = video_asset['id']
    return photo, video, photo_asset, video_asset

def test_live_photo_moved_is_linked_to_its_moved_video(library, immich):
    # Immich links the moved photo to the video with the same identifier
    #  which it read first, it can be the old one which is offline then
    photo, video, old_photo, old_video = _linked_live_photo(immich, library, 'Old')
    new_folder = os.path.join(library, '2019-05-May', 'New')
    os.makedirs(new_folder)
    shutil.move(photo, new_folder)
    shutil.move(video, new_folder)
    immich.scan()
    new_photo = immich.asset_for('New/2019-05-26_10-33-20-img_1234.heic')
    new_video = immich.asset_for('New/2019-05-26_10-33-20-img_1234.mov')
    new_video['visibility'] = 'hidden'
    new_photo['livePhotoVideoId'] = old_video['id']

    result = run_batch(immich)

    assert new_photo['livePhotoVideoId'] == new_video['id'], new_photo
    assert ('set_live_photo_video', new_photo['id'], new_video['id']) in immich.requests
    assert result[0] is True, result

@pytest.mark.parametrize('case', ['online', 'motion photo', 'two videos'])
def test_live_photo_link_which_is_not_repaired(library, immich, case):
    photo, video, photo_asset, video_asset = _linked_live_photo(immich, library, 'Old')
    if case == 'motion photo':
        # Its video is extracted by Immich, it is not a file of the library
        photo_asset['livePhotoVideoId'] = 'asset-of-immich'
    elif case == 'two videos':
        # The video it is linked to is offline but which one is its video
        #  cannot be told
        video_asset['isOffline'] = video_asset['isTrashed'] = True
        other = immich.add_asset(video_asset['originalPath'].replace('.mov', '.MOV'))
        other['visibility'] = 'hidden'
        immich.add_asset(video_asset['originalPath'].replace('.mov', '.mp4'))['visibility'] = 'hidden'
    linked = photo_asset['livePhotoVideoId']

    run_batch(immich)

    assert photo_asset['livePhotoVideoId'] == linked
    assert not [r for r in immich.requests if r[0] == 'set_live_photo_video'], immich.requests

@mock.patch('elodie.constants.dry_run', True)
@mock.patch('builtins.print')
def test_live_photo_link_dry_run(mock_print, library, immich):
    photo, video, old_photo, old_video = _linked_live_photo(immich, library, 'Old')
    old_video['isOffline'] = old_video['isTrashed'] = True
    new_video = immich.add_asset(old_video['originalPath'].replace('/Old/', '/New/'))
    new_video['visibility'] = 'hidden'
    old_photo['originalPath'] = old_photo['originalPath'].replace('/Old/', '/New/')

    run_batch(immich)

    assert old_photo['livePhotoVideoId'] == old_video['id']


def test_state_of_the_first_version_is_kept_and_no_file_is_touched(library, immich):
    # ~100k entries exist without a state version: loading them must not read
    #  or write a file, only the version is added.
    create_photo(library, 'a.jpg', album='Summer', rating=5)
    immich.scan()
    run_batch(immich)
    plugin = Immich()
    plugin.db.delete('state_version')
    state = plugin.load_state()
    before = {k: dict(v) for k, v in state.items()}

    with mock.patch('elodie.plugins.immich.immich.Base.get_class_by_file',
                    wraps=immich_module.Base.get_class_by_file) as get_class_by_file, \
            mock.patch.object(immich_module.Sync, 'write_file_state') as write:
        run_batch(immich)

    assert get_class_by_file.call_count == 0
    assert write.call_count == 0
    assert plugin.load_state() == before
    assert plugin.db.get('state_version') == immich_module.STATE_VERSION


def test_a_field_missing_in_the_baseline_is_unknown_not_removed():
    merged = immich_module.merge_states(
        {'albums': ['A']},  # no 'favorite' key
        {'albums': ['A'], 'favorite': True},
        {'albums': ['A'], 'favorite': False})
    assert merged == {'albums': ['A'], 'favorite': True}


def test_a_file_is_written_once_and_verify_accepts_it(library, immich):
    # A new album and a new favorite are written in one ExifTool call, and the
    #  checksum of the rewritten file is in the hash database
    from elodie.localstorage import Db
    create_photo(library, 'a.jpg')
    immich.scan()
    run_batch(immich)
    album_id = immich.add_album('Trip')
    immich.albums[album_id]['assetIds'].add(immich.asset_for('a.jpg')['id'])
    immich.asset_for('a.jpg')['isFavorite'] = True

    from elodie.external.pyexiftool import ExifTool
    with mock.patch('elodie.media.media.ExifTool.set_tags',
                    autospec=True, side_effect=ExifTool.set_tags) as spy:
        run_batch(immich)

    # The first call writes both fields, a later one is the move of the file
    #  into the folder of the album
    assert set(spy.call_args_list[0][0][1]) == {'XMP-xmpDM:Album', 'XMP:Rating'}
    assert file_state(library, 'a.jpg') == (['Trip'], True)
    path = find_file(library, 'a.jpg')
    db = Db.shared()
    assert db.checksum(path) in dict(db.all())


def test_a_file_which_could_not_be_written_is_tried_again_after_a_week(library, immich):
    path = create_file(library, 'clip.webm', 'video.webm')
    immich.scan()
    run_batch(immich)
    immich.add_album('Trip', ['clip.webm'])
    run_batch(immich)
    state = Immich().load_state()[immich.asset_for('clip.webm')['id']]
    assert state['writable'] is False and state['retry_after'] > time.time()

    with mock.patch.object(immich_module.Sync, 'write_file_state', return_value=False) as write:
        run_batch(immich)
        assert write.call_count == 0
        with mock.patch('elodie.plugins.immich.immich.time.time',
                        return_value=time.time() + Immich.RETRY_UNWRITABLE_AFTER + 1):
            with mock.patch.object(Immich, 'display') as display:
                run_batch(immich)
    assert write.call_count == 1
    # The second report is only logged
    assert not [c for c in display.call_args_list if 'cannot be stored' in c[0][0]]


def test_max_writes_per_run_spreads_the_writes_over_runs(library, immich):
    for name in ('a.jpg', 'b.jpg', 'c.jpg'):
        create_photo(library, name)
    immich.scan()
    run_batch(immich)
    for name in ('a.jpg', 'b.jpg', 'c.jpg'):
        immich.asset_for(name)['isFavorite'] = True
    with open('%s/config.ini' % constants.application_directory(), 'a') as f:
        f.write('max_writes_per_run=2\n')
    if hasattr(load_config, 'config'):
        del load_config.config

    first = run_batch(immich)
    favorites = [file_state(library, n)[1] for n in ('a.jpg', 'b.jpg', 'c.jpg')]
    second = run_batch(immich)
    after = [file_state(library, n)[1] for n in ('a.jpg', 'b.jpg', 'c.jpg')]

    assert first == (True, 2) and sorted(favorites) == [False, True, True]
    assert second == (True, 1) and after == [True, True, True]


# The inbox of edits made in Immich
def enable_inbox(owner=None):
    with open('%s/config.ini' % constants.application_directory(), 'a') as f:
        f.write('sidecar_inbox=yes\nsidecar_owner=%s\n' % (owner if owner is not None else os.getuid()))
    if hasattr(load_config, 'config'):
        del load_config.config


def make_sidecar(path, **tags):
    from elodie.external.pyexiftool import ExifTool
    sidecar = path + '.xmp'
    open(sidecar, 'w').close()
    args = ['-overwrite_original']
    for tag, value in tags.items():
        args.append('-%s^=%s' % (tag, value))
    ExifTool().execute(*[a.encode() for a in args + [sidecar]])
    return sidecar


def test_edits_of_immich_in_a_sidecar_are_written_to_the_file(library, immich):
    path = create_photo(library, 'a.jpg', album='Summer')
    create_photo(library, 'b.jpg')
    immich.scan()
    run_batch(immich)
    enable_inbox()
    sidecar = make_sidecar(path, Description='A beach', GPSLatitude=-33.8688, GPSLongitude=151.2093,
                           DateTimeOriginal='2025-01-02T08:15:00.000+01:00')

    result = run_batch(immich)

    assert result[0] is True
    assert not os.path.exists(sidecar) and not os.path.exists(sidecar + '.elodie-inbox')
    photo = Photo(find_file(library, 'a.jpg'))
    assert photo.get_description() == 'A beach'
    assert tuple(photo.get_date_taken())[:6] == (2025, 1, 2, 8, 15, 0)
    assert photo.get_coordinate('latitude') == pytest.approx(-33.8688, abs=1e-4)
    assert ('refresh_metadata', [immich.asset_for('a.jpg')['id']]) in immich.requests
    # The album stays, and the second run has nothing to do
    assert file_state(library, 'a.jpg')[0] == ['Summer']
    immich.requests.clear()
    assert run_batch(immich)[1] == 0
    assert not [r for r in immich.requests if r[0] == 'refresh_metadata']
    journal = open(Immich().db.db_file + '.journal').read().splitlines()
    assert len(journal) == 1 and 'A beach' in journal[0]


def test_the_inbox_is_off_by_default(library, immich):
    path = create_photo(library, 'a.jpg')
    immich.scan()
    run_batch(immich)
    sidecar = make_sidecar(path, Description='A beach')
    run_batch(immich)
    assert os.path.exists(sidecar)
    assert Photo(find_file(library, 'a.jpg')).get_description() is None


def test_the_inbox_needs_the_owner_of_the_sidecars(library, immich):
    with open('%s/config.ini' % constants.application_directory(), 'a') as f:
        f.write('sidecar_inbox=yes\n')
    if hasattr(load_config, 'config'):
        del load_config.config
    assert 'sidecar_owner must be a user name or number with sidecar_inbox' in Immich().check_config()


def test_a_sidecar_which_is_not_taken_stays_and_is_reported_once(library, immich):
    path = create_photo(library, 'a.jpg')
    immich.scan()
    run_batch(immich)
    enable_inbox()
    sidecar = make_sidecar(path, Description='x', Creator='someone else')

    with mock.patch.object(Immich, 'display') as first:
        run_batch(immich)
    with mock.patch.object(Immich, 'display') as second:
        run_batch(immich)

    assert os.path.exists(sidecar)
    assert [c for c in first.call_args_list if 'is not taken' in c[0][0]]
    assert not [c for c in second.call_args_list if 'is not taken' in c[0][0]]
    assert Photo(find_file(library, 'a.jpg')).get_description() is None


def test_a_sidecar_of_the_plugins_own_user_is_left_alone_silently(library, immich):
    # i.e. one the plugin put back: it is not an edit of Immich (the owner check of
    #  foreign users is in inbox_test.py)
    path = create_photo(library, 'a.jpg')
    immich.scan()
    run_batch(immich)
    enable_inbox(owner=os.getuid() + 1)
    sidecar = make_sidecar(path, Description='x')
    with mock.patch.object(Immich, 'display') as display:
        run_batch(immich)
    assert os.path.exists(sidecar)
    assert not [c for c in display.call_args_list if 'is not taken' in c[0][0]]
    assert Photo(find_file(library, 'a.jpg')).get_description() is None


def test_the_inbox_respects_max_writes_per_run_and_dry_run(library, immich):
    paths = [create_photo(library, '%d.jpg' % i) for i in range(3)]
    immich.scan()
    run_batch(immich)
    enable_inbox()
    with open('%s/config.ini' % constants.application_directory(), 'a') as f:
        f.write('max_writes_per_run=2\n')
    if hasattr(load_config, 'config'):
        del load_config.config
    sidecars = [make_sidecar(p, Description='d') for p in paths]

    constants.dry_run = True
    try:
        run_batch(immich)
    finally:
        constants.dry_run = False
    assert all(os.path.exists(s) for s in sidecars)

    run_batch(immich)
    assert sorted(os.path.exists(s) for s in sidecars) == [False, False, True]
    run_batch(immich)
    assert not any(os.path.exists(s) for s in sidecars)


def test_a_sidecar_left_under_the_working_name_is_taken_again(library, immich):
    path = create_photo(library, 'a.jpg')
    immich.scan()
    run_batch(immich)
    enable_inbox()
    sidecar = make_sidecar(path, Description='x')
    os.rename(sidecar, sidecar + '.elodie-inbox')

    run_batch(immich)

    assert Photo(find_file(library, 'a.jpg')).get_description() == 'x'
    assert not os.path.exists(sidecar + '.elodie-inbox')


# People, the archive mark and the tag trees
def configure(**keys):
    with open('%s/config.ini' % constants.application_directory(), 'a') as f:
        for key, value in keys.items():
            f.write('%s=%s\n' % (key, value))
    if hasattr(load_config, 'config'):
        del load_config.config


def set_people(immich, name, *people):
    immich.asset_for(name)['people'] = [
        {'id': 'p-' + n, 'name': n.strip('~'), 'isHidden': n.startswith('~')} for n in people]


def test_people_are_stored_in_the_files_and_names_of_others_stay(library, immich):
    path = create_photo(library, 'a.jpg')
    ExifTool().set_tags({'XMP:PersonInImage': ['Carl']}, path)
    immich.scan()
    configure(sync_people='yes')
    # A hidden person and one without a name are not stored
    set_people(immich, 'a.jpg', 'Ann', 'Bob', '~Hidden', '')

    run_batch(immich)
    assert Photo(find_file(library, 'a.jpg')).get_people() == ['Ann', 'Bob', 'Carl']
    first = [r for r in immich.requests if r != 'search_assets']

    set_people(immich, 'a.jpg', 'Bob')
    run_batch(immich)
    assert Photo(find_file(library, 'a.jpg')).get_people() == ['Bob', 'Carl']
    assert first.count(('set_favorite', [immich.asset_for('a.jpg')['id']], True)) <= 1

    # nothing changes, nothing is written
    with mock.patch.object(immich_module.Sync, 'write_file_state') as write:
        run_batch(immich)
    assert write.call_count == 0


def test_people_are_not_stored_unless_switched_on(library, immich):
    create_photo(library, 'a.jpg')
    immich.scan()
    set_people(immich, 'a.jpg', 'Ann')
    run_batch(immich)
    assert Photo(find_file(library, 'a.jpg')).get_people() == []


def test_switching_people_on_reads_the_existing_entries_once(library, immich):
    create_photo(library, 'a.jpg')
    create_photo(library, 'b.jpg')
    immich.scan()
    run_batch(immich)        # state of the first version, no people
    set_people(immich, 'a.jpg', 'Ann')
    configure(sync_people='yes')

    run_batch(immich)
    assert Photo(find_file(library, 'a.jpg')).get_people() == ['Ann']
    with mock.patch('elodie.plugins.immich.immich.Base.get_class_by_file',
                    wraps=immich_module.Base.get_class_by_file) as get_class_by_file:
        run_batch(immich)
    assert get_class_by_file.call_count == 0


def test_archived_photos_get_the_mark_and_new_marked_files_are_archived(library, immich):
    create_photo(library, 'a.jpg')
    path_b = create_photo(library, 'b.jpg')
    ExifTool().set_tags({'XMP:Archived': '1'}, path_b)
    immich.scan()
    configure(sync_archive='yes')
    immich.asset_for('a.jpg')['visibility'] = 'archive'

    run_batch(immich)

    assert Photo(find_file(library, 'a.jpg')).get_archived() is True
    assert immich.asset_for('b.jpg')['visibility'] == 'archive'
    # Immich wins afterwards: shown again there, the mark goes
    immich.asset_for('a.jpg')['visibility'] = 'timeline'
    run_batch(immich)
    assert Photo(find_file(library, 'a.jpg')).get_archived() is False
    assert Photo(find_file(library, 'b.jpg')).get_archived() is True


@pytest.mark.parametrize('baseline,file_value,immich_value,expected', [
    # Not synced yet: Immich's stack, else the file's is restored
    (immich_module.UNKNOWN, ['k', True], None, ['k', True]),
    (immich_module.UNKNOWN, ['k', True], ['s', False], ['s', False]),
    (immich_module.UNKNOWN, None, None, None),
    # Immich wins afterwards
    (['k', True], ['k', True], None, None),
    (['k', True], ['k', True], ['k', False], ['k', False]),
])
def test_merge_stack(baseline, file_value, immich_value, expected):
    assert immich_module.merge_stack(baseline, file_value, immich_value) == expected


def test_stacks_go_into_the_files_and_come_back_after_a_rebuild(library, immich):
    for name in ('a.jpg', 'b.jpg', 'c.jpg'):
        create_photo(library, name)
    immich.scan()
    configure(sync_stacks='yes')
    stack_id = immich.add_stack('b.jpg', 'a.jpg')

    run_batch(immich)
    assert Photo(find_file(library, 'a.jpg')).get_stack() == [stack_id, False]
    assert Photo(find_file(library, 'b.jpg')).get_stack() == [stack_id, True]
    assert Photo(find_file(library, 'c.jpg')).get_stack() is None

    # Immich is deleted and created again: the stack comes back with the
    #  primary of the files, and the files keep their key
    rebuilt = FakeImmich(library)
    rebuilt.ids = itertools.count(1000)
    rebuilt.scan()
    run_batch(rebuilt)
    stacked = [r for r in rebuilt.requests if r[0] == 'create_stack']
    assert stacked == [('create_stack', [rebuilt.asset_for('b.jpg')['id'], rebuilt.asset_for('a.jpg')['id']])]
    assert rebuilt.stack_of('b.jpg')[1] is True
    assert rebuilt.stack_of('c.jpg') is None
    signatures = [immich_module.file_signature(find_file(library, n)) for n in ('a.jpg', 'b.jpg')]

    rebuilt.requests = []
    run_batch(rebuilt)
    assert not [r for r in rebuilt.requests if r[0] == 'create_stack']
    assert [immich_module.file_signature(find_file(library, n)) for n in ('a.jpg', 'b.jpg')] == signatures
    assert Photo(find_file(library, 'a.jpg')).get_stack() == [stack_id, False]

    # Immich wins afterwards: a new primary, then the stack is gone
    stack = rebuilt.stacks[rebuilt.stack_of('a.jpg')[0]]
    stack['primary'] = rebuilt.asset_for('a.jpg')['id']
    run_batch(rebuilt)
    assert Photo(find_file(library, 'a.jpg')).get_stack() == [stack_id, True]
    assert Photo(find_file(library, 'b.jpg')).get_stack() == [stack_id, False]
    rebuilt.stacks.clear()
    run_batch(rebuilt)
    assert Photo(find_file(library, 'a.jpg')).get_stack() is None
    assert Photo(find_file(library, 'b.jpg')).get_stack() is None


def test_a_file_of_a_stack_waits_for_the_others_and_joins_the_stack_later(library, immich):
    path_a = create_photo(library, 'a.jpg')
    path_b = create_photo(library, 'b.jpg')
    Photo(path_a).set_stack(['key', True])
    Photo(path_b).set_stack(['key', False])
    later = os.path.join(os.path.dirname(library), 'b.jpg')
    shutil.move(path_b, later)
    immich.scan()
    configure(sync_stacks='yes')

    run_batch(immich)
    # A stack of one is no stack, the state stays unsaved until it is done
    assert not [r for r in immich.requests if r[0] == 'create_stack']
    assert Photo(path_a).get_stack() == ['key', True]

    shutil.move(later, path_b)
    immich.scan()
    run_batch(immich)
    assert immich.stack_of('a.jpg')[1] is True
    assert immich.stack_of('b.jpg')[0] == immich.stack_of('a.jpg')[0]

    # A third file with the key joins the stack the plugin made
    path_c = create_photo(library, 'c.jpg')
    Photo(path_c).set_stack(['key', False])
    immich.scan()
    run_batch(immich)
    assert immich.stack_of('c.jpg')[0] == immich.stack_of('a.jpg')[0]
    assert immich.stack_of('a.jpg')[1] is True
    assert len(immich.stacks) == 1
    assert Photo(path_c).get_stack() == ['key', False]


@mock.patch('builtins.print')
def test_a_dry_run_reports_the_stacks_and_changes_nothing(mock_print, library, immich):
    path_a = create_photo(library, 'a.jpg')
    path_b = create_photo(library, 'b.jpg')
    Photo(path_a).set_stack(['key', True])
    Photo(path_b).set_stack(['key', False])
    immich.scan()
    configure(sync_stacks='yes')

    with mock.patch('elodie.constants.dry_run', True):
        run_batch(immich)

    assert [r for r in immich.requests if r[0] == 'create_stack']
    assert immich.stacks == {}
    assert Immich().load_state() == {}


def test_albums_and_people_become_tags_and_other_tags_stay(library, immich):
    path = create_photo(library, 'a.jpg')
    # Tags of the file in the fields Immich would stop reading
    ExifTool().set_tags({'XMP:HierarchicalSubject': ['Trip|Sydney'], 'XMP:Subject': ['Trip', 'Sydney', 'Solo']}, path)
    immich.scan()
    configure(sync_keywords='yes', sync_people='yes')
    immich.add_album('Summer', ['a.jpg'])
    set_people(immich, 'a.jpg', 'Ann')

    run_batch(immich)
    photo = Photo(find_file(library, 'a.jpg'))
    assert sorted(photo.get_tag_paths()) == ['Albums/Summer', 'People/Ann', 'Solo', 'Trip/Sydney']

    # The file moved to the folder of its album, Immich sees a new asset
    immich.scan()
    set_people(immich, 'a.jpg', 'Ann')  # as the carry-over of faces does
    run_batch(immich)
    assert immich.albums_of('a.jpg') == ['Summer']

    # The trees follow, the other tags stay
    immich.albums[immich.album_id('Summer')]['assetIds'].clear()
    immich.add_album('Winter', ['a.jpg'])
    set_people(immich, 'a.jpg')
    run_batch(immich)
    photo = Photo(find_file(library, 'a.jpg'))
    assert sorted(photo.get_tag_paths()) == ['Albums/Winter', 'Solo', 'Trip/Sydney']  # no people left
    assert file_state(library, 'a.jpg')[0] == ['Winter']


def test_people_tags_stay_when_people_are_not_synced(library, immich):
    path = create_photo(library, 'a.jpg')
    Photo(path).set_tag_paths(['People/Dan', 'Mine'])
    immich.scan()
    configure(sync_keywords='yes')
    immich.add_album('Summer', ['a.jpg'])

    run_batch(immich)

    assert sorted(Photo(find_file(library, 'a.jpg')).get_tag_paths()) == ['Albums/Summer', 'Mine', 'People/Dan']


def test_names_in_the_file_which_immich_lacks_are_no_change_in_immich(library, immich):
    # i.e. the new asset of a moved file has no people yet, which the plugin
    #  cannot give it: runs must settle
    path = create_photo(library, 'a.jpg')
    Photo(path).set_people(['Ann'])
    immich.scan()
    configure(sync_people='yes', sync_keywords='yes')
    run_batch(immich)
    assert run_batch(immich) == (True, 0)
    assert run_batch(immich) == (True, 0)
    assert Photo(find_file(library, 'a.jpg')).get_people() == ['Ann']


def face(name, x1, y1, x2, y2, width=1000, height=800, hidden=False):
    return {'imageWidth': width, 'imageHeight': height, 'boundingBoxX1': x1, 'boundingBoxY1': y1,
            'boundingBoxX2': x2, 'boundingBoxY2': y2,
            'person': {'id': 'p-' + name, 'name': name, 'isHidden': hidden} if name is not None else None}


def faces_of(immich, name, *faces):
    asset = immich.asset_for(name)
    asset['faces'] = list(faces)
    asset['people'] = [dict(f['person']) for f in faces if f['person']]


def region_names(path):
    size, listed = Photo(path).get_region_info()
    return size, sorted((r.get('Name'), r.get('Description')) for r in listed)


def test_faces_become_regions_in_the_stored_image(library, immich):
    path = create_photo(library, 'a.jpg')
    ExifTool().set_tags({'EXIF:Orientation': 6}, path)
    immich.scan()
    configure(sync_people='yes', sync_faces='yes')
    faces_of(immich, 'a.jpg', face('Ann', 100, 80, 300, 240), face('Bob', 600, 400, 800, 560, hidden=True),
             face(None, 0, 0, 10, 10))

    run_batch(immich)

    photo = Photo(find_file(library, 'a.jpg'))
    size, listed = photo.get_region_info()
    assert size == photo.get_image_size()
    assert [r['Name'] for r in listed] == ['Ann']
    area = listed[0]['Area']
    from elodie.tests.plugins.immich.regions_test import immich_orient
    assert immich_orient(*[float(area[k]) for k in 'XYWH'], 6) == pytest.approx((0.2, 0.2, 0.2, 0.2), abs=1e-5)
    assert photo.get_people() == ['Ann']
    # Nothing changed: the faces are not fetched again
    immich.requests.clear()
    run_batch(immich)
    assert not [r for r in immich.requests if r[0] == 'get_faces']


def test_regions_of_other_programs_stay_and_a_removed_person_loses_its_region(library, immich):
    path = create_photo(library, 'a.jpg')
    size = Photo(path).get_image_size()
    foreign = {'Name': 'Carl', 'Type': 'Face', 'Area': {'X': 0.5, 'Y': 0.5, 'W': 0.1, 'H': 0.1, 'Unit': 'normalized'}}
    ExifTool().set_tags({'XMP-mwg-rs:RegionInfo': regions_module.struct_argument([foreign], *size)}, path)
    immich.scan()
    configure(sync_people='yes', sync_faces='yes')
    faces_of(immich, 'a.jpg', face('Ann', 100, 80, 300, 240))
    run_batch(immich)
    assert region_names(find_file(library, 'a.jpg'))[1] == [('Ann', 'elodie-immich'), ('Carl', None)]

    faces_of(immich, 'a.jpg')
    run_batch(immich)
    assert region_names(find_file(library, 'a.jpg'))[1] == [('Carl', None)]
    assert Photo(find_file(library, 'a.jpg')).get_people() == []


def test_regions_are_left_alone_when_another_program_wrote_them_for_another_size(library, immich):
    path = create_photo(library, 'a.jpg')
    size = Photo(path).get_image_size()
    foreign = {'Name': 'Carl', 'Type': 'Face', 'Area': {'X': 0.5, 'Y': 0.5, 'W': 0.1, 'H': 0.1, 'Unit': 'normalized'}}
    ExifTool().set_tags({'XMP-mwg-rs:RegionInfo': regions_module.struct_argument([foreign], size[0] * 2, size[1] * 2)}, path)
    immich.scan()
    configure(sync_people='yes', sync_faces='yes')
    faces_of(immich, 'a.jpg', face('Ann', 100, 80, 300, 240))

    run_batch(immich)

    found = find_file(library, 'a.jpg')
    assert region_names(found) == ((size[0] * 2, size[1] * 2), [('Carl', None)])
    assert Photo(found).get_people() == ['Ann']


def test_sync_faces_needs_sync_people(library, immich):
    configure(sync_faces='yes')
    assert 'sync_faces needs sync_people' in Immich().check_config()


# Moves for edits, and the faces of regions on the new asset
def photo_with_dates(library, name, date='2015:12:05 00:59:26'):
    path = create_photo(library, name)
    ExifTool().set_tags({'EXIF:DateTimeOriginal': date, 'EXIF:CreateDate': date}, path)
    return path


def test_an_edit_of_the_date_moves_the_file_and_the_new_asset_gets_its_state(library, immich):
    path = photo_with_dates(library, 'a.jpg')
    immich.scan()
    immich.asset_for('a.jpg')['isFavorite'] = True
    run_batch(immich)
    enable_inbox()
    configure(move_on='metadata')
    sidecar = make_sidecar(path, DateTimeOriginal='2025-01-02T08:15:00.000+01:00')

    run_batch(immich)

    moved = find_file(library, 'a.jpg')
    assert '2025-01-Jan' in moved and moved != path and not os.path.exists(path)
    assert not os.path.exists(sidecar)
    assert tuple(Photo(moved).get_date_taken())[:6] == (2025, 1, 2, 8, 15, 0)
    assert Immich().db.get('pending_moves')[moved]['old_asset'] == immich.asset_for('a.jpg')['id']

    # Immich scans: a new asset with nothing. The file brings the favorite back
    immich.scan()
    run_batch(immich)
    assert immich.asset_for('a.jpg')['originalPath'].endswith('/' + os.path.basename(moved))
    assert '/2025-01-Jan/' in immich.asset_for('a.jpg')['originalPath']
    assert immich.asset_for('a.jpg')['isFavorite'] is True
    assert not Immich().db.get('pending_moves')


def test_a_file_is_not_moved_for_a_date_edit_unless_move_on_is_metadata(library, immich):
    path = photo_with_dates(library, 'a.jpg')
    immich.scan()
    run_batch(immich)
    enable_inbox()
    make_sidecar(path, DateTimeOriginal='2025-01-02T08:15:00.000+01:00')
    run_batch(immich)
    assert find_file(library, 'a.jpg') == path
    assert Photo(path).get_date_taken()[0] == 2025


def test_a_file_in_another_folder_for_other_reasons_stays_when_only_the_description_is_edited(library, immich):
    path = photo_with_dates(library, 'a.jpg')
    odd = os.path.join(library, 'odd')
    os.makedirs(odd)
    shutil.move(path, os.path.join(odd, 'a.jpg'))
    path = os.path.join(odd, 'a.jpg')
    immich.scan()
    run_batch(immich)
    enable_inbox()
    configure(move_on='metadata')
    make_sidecar(path, Description='x')
    run_batch(immich)
    assert find_file(library, 'a.jpg') == path
    assert Photo(path).get_description() == 'x'


def test_max_moves_per_run(library, immich):
    paths = [photo_with_dates(library, '%d.jpg' % i) for i in range(3)]
    immich.scan()
    run_batch(immich)
    enable_inbox()
    configure(move_on='metadata', max_moves_per_run=2)
    for p in paths:
        make_sidecar(p, DateTimeOriginal='2025-01-02T08:15:00.000+01:00')
    run_batch(immich)
    assert sum('2025-01-Jan' in f for f in [find_file(library, '%d.jpg' % i) for i in range(3)]) == 2
    # The edit itself was taken for all of them
    assert [tuple(Photo(find_file(library, '%d.jpg' % i)).get_date_taken())[0] for i in range(3)] == [2025] * 3


def test_move_on_needs_the_inbox_and_a_known_value(library, immich):
    configure(move_on='metadata')
    assert 'move_on=metadata needs sidecar_inbox' in Immich().check_config()


def test_faces_of_the_regions_are_restored_on_a_new_asset(library, immich):
    path = create_photo(library, 'a.jpg')
    ExifTool().set_tags({'EXIF:Orientation': 6}, path)
    immich.scan()
    configure(sync_people='yes', sync_faces='yes', faces_restore_after_minutes=0)
    faces_of(immich, 'a.jpg', face('Ann', 100, 80, 300, 240), face('Bob', 600, 400, 800, 560))
    run_batch(immich)
    found = find_file(library, 'a.jpg')
    assert [r['Name'] for r in Photo(found).get_region_info()[1]] == ['Ann', 'Bob']

    # A new asset without people: Immich detected an unnamed face where Ann is
    asset = immich.asset_for('a.jpg')
    immich.assets.pop(asset['id'])
    new = immich.add_asset(asset['originalPath'])
    new['faces'] = [dict(face(None, 100, 80, 300, 240), id='detected-1')]
    new['people'] = []
    state = Immich().load_state()
    state.pop(asset['id'])
    Immich().save_state(state)

    run_batch(immich)

    requests = [r for r in immich.requests if r[0] in ('name_face', 'create_face')]
    assert [r[0] for r in requests] == ['name_face', 'create_face']
    assert requests[0][1] == 'detected-1'
    assert sorted(p['name'] for p in immich.asset_for('a.jpg')['people']) == ['Ann', 'Bob']
    # The next run has nothing to restore
    immich.requests.clear()
    run_batch(immich)
    assert not [r for r in immich.requests if r[0] in ('name_face', 'create_face', 'create_person')]


def test_a_detected_face_in_a_person_without_a_name_is_named(library, immich):
    # Facial recognition clusters the detected faces into unnamed people before
    #  the plugin runs: a second face for Ann was added on a real Immich.
    create_photo(library, 'a.jpg')
    immich.scan()
    configure(sync_people='yes', sync_faces='yes', faces_restore_after_minutes=0)
    faces_of(immich, 'a.jpg', face('Ann', 100, 80, 300, 240))
    run_batch(immich)
    asset = immich.asset_for('a.jpg')
    immich.assets.pop(asset['id'])
    new = immich.add_asset(asset['originalPath'])
    new['faces'] = [dict(face('', 100, 80, 300, 240), id='detected-1')]
    new['people'] = []
    state = Immich().load_state()
    state.pop(asset['id'])
    Immich().save_state(state)

    run_batch(immich)

    requests = [r for r in immich.requests if r[0] in ('name_face', 'create_face')]
    assert [r[:2] for r in requests] == [('name_face', 'detected-1')]
    assert [p['name'] for p in immich.asset_for('a.jpg')['people']] == ['Ann']


def test_faces_are_only_restored_once_immich_had_time_to_detect_them(library, immich):
    path = create_photo(library, 'a.jpg')
    immich.scan()
    configure(sync_people='yes', sync_faces='yes')    # 60 minutes
    faces_of(immich, 'a.jpg', face('Ann', 100, 80, 300, 240))
    run_batch(immich)
    asset = immich.asset_for('a.jpg')
    immich.assets.pop(asset['id'])
    new = immich.add_asset(asset['originalPath'])
    new['createdAt'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    state = Immich().load_state()
    state.pop(asset['id'])
    Immich().save_state(state)

    run_batch(immich)
    assert not [r for r in immich.requests if r[0] == 'create_face']
    assert Immich().load_state()[new['id']]['faces_pending'] is True
    # The regions stay in the file meanwhile
    assert [r['Name'] for r in Photo(find_file(library, 'a.jpg')).get_region_info()[1]] == ['Ann']

    new['createdAt'] = '2020-01-01T00:00:00.000Z'
    run_batch(immich)
    assert [r for r in immich.requests if r[0] == 'create_face']
    assert 'faces_pending' not in Immich().load_state()[new['id']]


# The manifest
def manifest_file(library):
    return os.path.join(library, '.immich-manifest.json')


def test_the_manifest_keeps_what_belongs_to_no_file_and_brings_it_back_on_a_rebuilt_immich(library, immich):
    import json
    path = create_photo(library, 'a.jpg')
    create_photo(library, 'b.jpg')
    immich.scan()
    configure(sync_people='yes', sync_faces='yes', sync_manifest='yes', faces_restore_after_minutes=0)
    faces_of(immich, 'a.jpg', face('Ann', 100, 80, 300, 240))
    immich.persons['ann'] = 'person-ann'
    immich.person_attributes['Ann'] = {'birthDate': '1990-05-17', 'isHidden': False, 'isFavorite': True}
    album_id = immich.add_album('Summer', ['a.jpg', 'b.jpg'])
    immich.albums[album_id].update(description='Holidays', order='asc', cover=immich.asset_for('b.jpg')['id'])

    run_batch(immich)
    # The album moved the files; Immich scans, the albums come back from the files
    manifest = json.load(open(manifest_file(library)))
    assert manifest['people']['Ann'] == {'birthDate': '1990-05-17', 'isFavorite': True, 'isHidden': False}
    assert manifest['albums']['Summer']['description'] == 'Holidays'
    assert manifest['albums']['Summer']['order'] == 'asc'
    assert manifest['albums']['Summer']['cover'].endswith('b.jpg')

    # A new, empty Immich scans the same library
    rebuilt = FakeImmich(library)
    rebuilt.ids = itertools.count(1000)   # a new Immich has new IDs
    rebuilt.scan()
    run_batch(rebuilt)
    run_batch(rebuilt)

    album = [a for a in rebuilt.albums.values() if a['albumName'] == 'Summer'][0]
    assert (album['description'], album['order']) == ('Holidays', 'asc')
    assert rebuilt.paths_cover(album) .endswith('b.jpg')
    assert rebuilt.person_attributes['Ann'] == {'birthDate': '1990-05-17', 'isHidden': False, 'isFavorite': True}
    assert sorted(p['name'] for p in rebuilt.asset_for('a.jpg')['people']) == ['Ann']
    # The manifest survived the rebuild
    assert json.load(open(manifest_file(library)))['people']['Ann']['birthDate'] == '1990-05-17'


def test_the_manifest_is_off_by_default_and_unusable_ones_are_ignored(library, immich):
    create_photo(library, 'a.jpg')
    immich.scan()
    run_batch(immich)
    assert not os.path.exists(manifest_file(library))

    configure(sync_manifest='yes')
    with open(manifest_file(library), 'w') as f:
        f.write('{broken')
    run_batch(immich)
    assert 'albums' in open(manifest_file(library)).read()


def test_entries_immich_lacks_are_kept_for_a_while(library):
    from elodie.plugins.immich import manifest
    old = {'people': {'Ann': {'isHidden': False, 'missingSince': 100}}, 'albums': {'Gone': {'order': 'asc'}}}
    merged = manifest.merge(old, {}, {}, now=100 + manifest.MISSING_FOR - 1)
    assert 'Ann' in merged['people'] and 'Gone' in merged['albums']
    merged = manifest.merge(old, {}, {}, now=100 + manifest.MISSING_FOR + 1)
    assert merged['people'] == {} and 'Gone' in merged['albums']


def test_the_cover_of_an_album_is_restored_when_its_file_moved(library, immich):
    import json
    create_photo(library, 'a.jpg', album='Summer')
    create_photo(library, 'b.jpg', album='Summer')
    immich.scan()
    configure(sync_manifest='yes')
    album_id = immich.add_album('Summer', ['a.jpg', 'b.jpg'])
    immich.albums[album_id]['cover'] = immich.asset_for('b.jpg')['id']
    run_batch(immich)
    manifest = json.load(open(manifest_file(library)))
    assert manifest['albums']['Summer']['cover'].endswith('b.jpg')

    # b.jpg moves (another album) and so becomes a new asset; Immich picks another cover
    immich.add_album('Winter', ['b.jpg'])
    run_batch(immich)
    immich.scan()
    immich.albums[album_id]['cover'] = immich.asset_for('a.jpg')['id']
    run_batch(immich)

    assert immich.albums[album_id]['cover'] == immich.asset_for('b.jpg')['id']
    assert json.load(open(manifest_file(library)))['albums']['Summer']['cover'].endswith('b.jpg')


def test_the_sidecar_of_a_file_which_cannot_store_it_is_kept_and_put_back_after_a_purge(library, immich):
    path = create_file(library, 'clip.webm', 'video.webm')
    immich.scan()
    run_batch(immich)
    enable_inbox()
    sidecar = make_sidecar(path, Description='only in the sidecar')
    content = open(sidecar, 'rb').read()

    with mock.patch.object(Immich, 'display') as first:
        run_batch(immich)
    assert os.path.exists(sidecar)
    assert [c for c in first.call_args_list if 'is not taken' in c[0][0]]
    backup = Immich().db.db_file + '.sidecars/' + os.path.relpath(path, library) + '.xmp'
    assert open(backup, 'rb').read() == content

    # Immich purges the asset: it deletes the sidecar it wrote, the original stays
    os.remove(sidecar)
    with mock.patch.object(Immich, 'display') as second:
        run_batch(immich)
    assert open(sidecar, 'rb').read() == content
    assert [c for c in second.call_args_list if 'Put back the sidecar' in c[0][0]]
    # and nothing more to do afterwards
    with mock.patch.object(Immich, 'display') as third:
        run_batch(immich)
    assert not [c for c in third.call_args_list if 'Put back' in c[0][0]]


def test_the_sidecar_is_put_back_also_when_the_purged_asset_is_gone_from_immich(library, immich):
    path = create_file(library, 'clip.webm', 'video.webm')
    immich.scan()
    run_batch(immich)
    enable_inbox()
    sidecar = make_sidecar(path, Description='only in the sidecar')
    content = open(sidecar, 'rb').read()
    run_batch(immich)
    os.remove(sidecar)
    immich.assets.pop(immich.asset_for('clip.webm')['id'])

    run_batch(immich)

    assert open(sidecar, 'rb').read() == content


# Files ExifTool cannot write keep their state in the sidecar
def sidecar_albums(path):
    from elodie.plugins.immich import sidecar_media
    media = sidecar_media.open_for_reading(path)
    return get_album_names(media.get_album()), media.get_rating()


def test_the_state_of_a_webm_is_kept_in_its_sidecar_and_survives_a_rebuild(library, immich):
    path = create_file(library, 'clip.webm', 'video.webm')
    immich.scan()
    run_batch(immich)
    configure(unwritable_sidecars='yes')
    immich.add_album('Trip', ['clip.webm'])
    immich.asset_for('clip.webm')['isFavorite'] = True

    with mock.patch.object(Immich, 'display') as display:
        run_batch(immich)
    assert not [c for c in display.call_args_list if 'cannot be stored' in c[0][0]]
    # The file moved to the folder of its album, with its sidecar
    moved = find_file(library, 'clip.webm')
    assert 'Trip' in moved and moved != path
    assert sidecar_albums(moved) == (['Trip'], 5)
    assert not os.path.exists(path + '.xmp')

    # The next runs have nothing to do, also after a scan (the file is a new asset)
    immich.scan()
    run_batch(immich)
    assert run_batch(immich) == (True, 0)

    # A new Immich: albums and favorite come back from the sidecar
    rebuilt = FakeImmich(library)
    rebuilt.ids = itertools.count(1000)
    rebuilt.scan()
    run_batch(rebuilt)
    assert rebuilt.albums_of('clip.webm') == ['Trip']
    assert rebuilt.asset_for('clip.webm')['isFavorite'] is True


def test_a_webm_without_a_sidecar_is_synced_when_switched_on_from_the_start(library, immich):
    # Seen in a rehearsal on mill: the state of a new asset was read from a
    #  sidecar which did not exist yet, and the sync of the file failed
    configure(unwritable_sidecars='yes', sync_people='yes', sync_faces='yes',
              sync_archive='yes', sync_keywords='yes')
    path = create_file(library, 'clip.webm', 'video.webm')
    immich.scan()
    with mock.patch.object(Immich, 'display') as display:
        run_batch(immich)
    assert not [c for c in display.call_args_list if 'Could not sync' in c[0][0]]
    assert not os.path.exists(path + '.xmp')

    immich.add_album('Trip', ['clip.webm'])
    run_batch(immich)
    assert sidecar_albums(find_file(library, 'clip.webm')) == (['Trip'], None)


def test_a_sidecar_of_immich_keeps_its_edits_when_the_plugin_takes_it_over(library, immich):
    path = create_file(library, 'clip.webm', 'video.webm')
    immich.scan()
    run_batch(immich)
    configure(unwritable_sidecars='yes')
    make_sidecar(path, Description='An edit of Immich')
    immich.add_album('Trip', ['clip.webm'])

    # The sidecar belongs to another user: the plugin replaces it with a copy of its own
    with mock.patch('elodie.plugins.immich.sidecar_media.os.getuid', return_value=os.getuid() + 1):
        run_batch(immich)

    moved = find_file(library, 'clip.webm')
    sidecar = moved + '.xmp'
    assert 'An edit of Immich' in open(sidecar, errors='replace').read()
    assert sidecar_albums(moved)[0] == ['Trip']
    assert not os.path.exists(sidecar + '.elodie-copy')


def test_formats_exiftool_cannot_write_are_not_touched_unless_switched_on(library, immich):
    path = create_file(library, 'clip.webm', 'video.webm')
    immich.scan()
    run_batch(immich)
    immich.add_album('Trip', ['clip.webm'])
    run_batch(immich)
    assert not os.path.exists(path + '.xmp') and find_file(library, 'clip.webm') == path


def test_shared_links_and_stack_are_carried_over_to_the_new_asset_of_a_moved_file(library, immich):
    create_photo(library, 'a.jpg')
    immich.scan()
    run_batch(immich)
    old = immich.asset_for('a.jpg')['id']
    configure(carry_over_links='yes')
    immich.add_album('Trip', ['a.jpg'])

    run_batch(immich)       # the album moves the file
    immich.scan()
    run_batch(immich)       # the new asset
    new = immich.asset_for('a.jpg')['id']

    copies = [r for r in immich.requests if r[0] == 'copy_asset']
    assert copies == [('copy_asset', old, new)]
    assert not Immich().db.get('pending_moves')
    immich.requests.clear()
    run_batch(immich)
    assert not [r for r in immich.requests if r[0] == 'copy_asset']


def test_nothing_is_copied_unless_switched_on(library, immich):
    create_photo(library, 'a.jpg')
    immich.scan()
    run_batch(immich)
    immich.add_album('Trip', ['a.jpg'])
    run_batch(immich)
    immich.scan()
    run_batch(immich)
    assert not [r for r in immich.requests if r[0] == 'copy_asset']
