"""
Immich plugin which keeps albums and favorites in sync between an Elodie
library and Immich, which reads the library as an external library.

- Albums and favorites changed in Immich are written to the files, which
  Elodie then organizes, i.e. moves to the folder of their album.
- Albums and favorites stored in the files, i.e. set with ``elodie.py update``
  or when importing, are applied in Immich.

Each run compares three states of every asset: the one both sides had after
the last run, the file now and Immich now. A change on one side is applied to
the other one. When both changed, albums are merged and Immich wins for the
favorite. A file is only read again when it changed since the last run.

Requires Immich 3.2 or later.

.. moduleauthor:: Jaisen Mathai <jaisen@jmathai.com>
"""

import datetime
import os
import pwd
import time

import requests

from elodie import constants
from elodie.filesystem import FileSystem
from elodie.localstorage import Db
from elodie.plugins.immich import inbox
from elodie.plugins.immich import manifest as manifest_module
from elodie.plugins.immich import regions
from elodie.plugins.immich import sidecar_media
from elodie.media.base import Base
from elodie.media.photo import Photo
from elodie.media.video import Video
from elodie.plugins.plugins import PluginBase

#: Oldest Immich version with the search filters this plugin uses.
MINIMUM_IMMICH_VERSION = (3, 2, 0)

#: A rating of 5 in the file is a favorite in Immich.
FAVORITE_RATING = 5

#: Multiple albums are stored in the file separated by it, i.e. "A;B".
ALBUM_SEPARATOR = ';'

#: Immich has photos and videos.
MEDIA_CLASSES = (Photo, Video)


def is_album_name_storable(name):
    """Check if an album name can be stored in a file. Elodie uses it as a
    folder name, it must not be a path, i.e. "../Trip" or "2024/Trip".
    """
    return (name == name.strip() and name not in ('', '.', '..') and
            ALBUM_SEPARATOR not in name and
            '/' not in name and '\\' not in name)


class ImmichError(Exception):
    """A request to Immich failed."""
    pass


class ImmichApiClient(object):
    """Client for the parts of the Immich API this plugin uses.

    Failed requests are retried when Immich is busy (HTTP 429) or temporarily
    unavailable (HTTP 5xx, connection errors). Methods which change something
    only print what they would do in dry-run mode.
    """

    RETRY_STATUS = (429, 500, 502, 503, 504)
    #: Number of results per page when searching, the maximum of Immich.
    PAGE_SIZE = 1000
    #: Number of assets per request when changing many assets at once.
    CHUNK_SIZE = 500

    def __init__(self, api_url, api_key, timeout=30, retries=4, backoff=1.0):
        self.api_url = api_url.rstrip('/')
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.session = requests.Session()
        self.session.headers.update({
            'x-api-key': api_key,
            'Accept': 'application/json',
        })

    def _request(self, method, endpoint, retry=True, **kwargs):
        """Make a request and return its decoded JSON response.

        :param bool retry: Retry on errors which may be temporary. Disable it
            for requests which must not be repeated, i.e. creating an album.
        :raises ImmichError: when the request failed.
        """
        url = self.api_url + endpoint
        kwargs.setdefault('timeout', self.timeout)
        attempts = self.retries + 1 if retry else 1
        for attempt in range(attempts):
            last_attempt = attempt == attempts - 1
            try:
                response = self.session.request(method, url, **kwargs)
            except (requests.ConnectionError, requests.Timeout) as e:
                if last_attempt:
                    raise ImmichError('{} {} failed: {}'.format(
                        method, endpoint, e))
                delay = self.backoff * 2 ** attempt
            else:
                if response.status_code < 400:
                    return self._decode(response, method, endpoint)
                if response.status_code == 406:
                    # The web app of Immich for a JSON request
                    raise self._not_the_api(method, endpoint)
                if (response.status_code not in self.RETRY_STATUS or
                        last_attempt):
                    raise ImmichError('{} {} failed: HTTP {} {}'.format(
                        method, endpoint, response.status_code,
                        response.text[:200]))
                delay = self._retry_after(response, attempt)
            time.sleep(delay)

    def _decode(self, response, method, endpoint):
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            # i.e. the web app of Immich which answers with HTML
            raise self._not_the_api(method, endpoint)

    def _not_the_api(self, method, endpoint):
        return ImmichError(
            '{} {} failed: not a response of the Immich API, api_url must '
            'end with /api'.format(method, endpoint))

    def _retry_after(self, response, attempt):
        try:
            return float(response.headers['Retry-After'])
        except (KeyError, ValueError):
            return self.backoff * 2 ** attempt

    def get_version(self):
        """Get the version of the Immich server.

        :returns: tuple of (major, minor, patch)
        """
        version = self._request('GET', '/server/version')
        return (version['major'], version['minor'], version['patch'])

    def get_my_user_id(self):
        """Get the ID of the user of the API key."""
        return self._request('GET', '/users/me')['id']

    def get_albums(self, owned=False, asset_id=None):
        """Get the albums the user can see.

        :param bool owned: Only the albums of the user, not the ones other
            users share with them.
        :param str asset_id: Only the albums which contain the asset.
        """
        params = {}
        if owned:
            params['isOwned'] = 'true'
        if asset_id:
            params['assetId'] = asset_id
        return self._request('GET', '/albums', params=params)

    def create_album(self, name):
        """Create an album.

        :returns: dict of the album
        """
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would create album: {}'.format(name))
            return {'id': 'dry-run-album-id', 'albumName': name}
        # Not retried, a request which timed out may have created it.
        return self._request('POST', '/albums', retry=False,
                             json={'albumName': name})

    def add_assets_to_album(self, album_id, asset_ids):
        """Add assets to an album.

        :returns: set of the asset IDs which could not be added
        """
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would add {} assets to album {}'.format(
                len(asset_ids), album_id))
            return set()
        return self._change_album(
            'PUT', album_id, asset_ids, ignore_error='duplicate')

    def remove_assets_from_album(self, album_id, asset_ids):
        """Remove assets from an album.

        :returns: set of the asset IDs which could not be removed
        """
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would remove {} assets from album '
                  '{}'.format(len(asset_ids), album_id))
            return set()
        return self._change_album(
            'DELETE', album_id, asset_ids, ignore_error='not_found')

    def _change_album(self, method, album_id, asset_ids, ignore_error):
        failed = set()
        asset_ids = sorted(asset_ids)
        for start in range(0, len(asset_ids), self.CHUNK_SIZE):
            chunk = asset_ids[start:start + self.CHUNK_SIZE]
            results = self._request(
                method, '/albums/{}/assets'.format(album_id),
                json={'ids': chunk})
            for result in results or []:
                # Adding an asset which is in the album already is a
                #  "duplicate", removing one which is not a "not_found".
                if not result.get('success') and \
                        result.get('error') != ignore_error:
                    failed.add(result.get('id'))
        return failed

    def set_favorite(self, asset_ids, is_favorite):
        """Set or clear the favorite of assets."""
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would set favorite to {} for {} '
                  'assets'.format(is_favorite, len(asset_ids)))
            return
        asset_ids = sorted(asset_ids)
        for start in range(0, len(asset_ids), self.CHUNK_SIZE):
            self._request('PUT', '/assets', json={
                'ids': asset_ids[start:start + self.CHUNK_SIZE],
                'isFavorite': is_favorite,
            })

    def refresh_metadata(self, asset_ids):
        """Ask Immich to read the metadata of assets from their files again.
        Needs the permission job.create."""
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would refresh the metadata of {} '
                  'assets'.format(len(asset_ids)))
            return
        asset_ids = sorted(asset_ids)
        for start in range(0, len(asset_ids), self.CHUNK_SIZE):
            self._request('POST', '/assets/jobs', json={
                'assetIds': asset_ids[start:start + self.CHUNK_SIZE],
                'name': 'refresh-metadata',
            })

    def set_live_photo_video(self, asset_id, video_id):
        """Link the photo of a Live Photo to its video."""
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would link asset {} to its video '
                  '{}'.format(asset_id, video_id))
            return
        self._request('PUT', '/assets/%s' % asset_id,
                      json={'livePhotoVideoId': video_id})

    def copy_asset(self, source_id, target_id):
        """Give an asset the shared links and the stack of another one, i.e.
        the old asset of a file which moved. Albums, favorite and sidecar stay
        with the file. Needs the permission asset.copy."""
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would copy shared links and stack from '
                  '{} to {}'.format(source_id, target_id))
            return
        self._request('PUT', '/assets/copy', retry=False, json={
            'sourceId': source_id, 'targetId': target_id,
            'sharedLinks': True, 'stack': True, 'albums': False,
            'favorite': False, 'sidecar': False})

    def find_person(self, name):
        """The ID of the person with a name, None if there is none. Needs
        the permission person.read."""
        page = 1
        while True:
            result = self._request('GET', '/people', params={
                'name': name, 'withHidden': 'true', 'page': page,
                'size': 1000}) or {}
            for person in result.get('people') or []:
                if person.get('name', '').lower() == name.lower():
                    return person['id']
            if not result.get('hasNextPage'):
                return None
            page += 1

    def get_people(self):
        """All named people of the user, hidden ones too. Needs person.read.

        :returns: list of person dicts
        """
        people = []
        page = 1
        while True:
            result = self._request('GET', '/people', params={
                'withHidden': 'true', 'page': page, 'size': 1000}) or {}
            people.extend(p for p in result.get('people') or []
                          if p.get('name'))
            if not result.get('hasNextPage'):
                return people
            page += 1

    def create_person(self, name, attributes=None):
        """Create a person, needs person.create.

        :param dict attributes: birthDate, isHidden, isFavorite, color
        """
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would create person: {}'.format(name))
            return 'dry-run-person-id'
        body = {'name': name}
        body.update({k: v for k, v in (attributes or {}).items()
                     if v is not None})
        return self._request('POST', '/people', retry=False,
                             json=body)['id']

    def update_album(self, album_id, **fields):
        """Change an album's description, order or cover
        (albumThumbnailAssetId). Needs album.update."""
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would update album {}'.format(album_id))
            return
        self._request('PATCH', '/albums/{}'.format(album_id), json=fields)

    def create_face(self, asset_id, person_id, box):
        """Add a face of a person to an asset, needs face.create.

        :param tuple box: Image width, height, x, y, width, height as
            region_to_face_box() returns them.
        """
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would add a face to asset {}'.format(
                asset_id))
            return
        image_width, image_height, x, y, width, height = box
        self._request('POST', '/faces', retry=False, json={
            'assetId': asset_id, 'personId': person_id,
            'imageWidth': image_width, 'imageHeight': image_height,
            'x': x, 'y': y, 'width': width, 'height': height})

    def name_face(self, face_id, person_id):
        """Give a detected face to a person, needs face.update. Immich takes
        the person in the path and the face in the body."""
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would name face {}'.format(face_id))
            return
        self._request('PUT', '/faces/{}'.format(person_id),
                      json={'id': face_id})

    def get_faces(self, asset_id):
        """The faces of an asset with their people and boxes. Needs the
        permission face.read."""
        return self._request('GET', '/faces', params={'id': asset_id}) or []

    def set_archived(self, asset_ids, archived):
        """Archive assets or show them in the timeline again."""
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would set archived to {} for {} '
                  'assets'.format(archived, len(asset_ids)))
            return
        asset_ids = sorted(asset_ids)
        for start in range(0, len(asset_ids), self.CHUNK_SIZE):
            self._request('PUT', '/assets', json={
                'ids': asset_ids[start:start + self.CHUNK_SIZE],
                'visibility': 'archive' if archived else 'timeline',
            })

    def get_stacks(self):
        """All stacks of the user with their assets. Needs stack.read.

        :returns: list of stack dicts
        """
        return self._request('GET', '/stacks') or []

    def create_stack(self, asset_ids):
        """Stack assets, the first one is shown for the stack. Immich merges
        the stacks whose primary asset is among them into the new one. Needs
        stack.create.

        :returns: dict of the stack, None in dry-run mode
        """
        if constants.dry_run:
            print('[DRY-RUN][Immich] Would stack {} assets'.format(
                len(asset_ids)))
            return None
        return self._request('POST', '/stacks', retry=False,
                             json={'assetIds': list(asset_ids)})

    def search_assets(self, search_filter, with_people=False):
        """Search for assets, following all pages of the results.

        :param dict search_filter: A SearchFilter of the Immich API.
        :param bool with_people: Include the people of the assets.
        :returns: generator of asset dicts
        """
        cursor = None
        while True:
            payload = {'filter': search_filter, 'size': self.PAGE_SIZE}
            if with_people:
                payload['withPeople'] = True
            if cursor:
                payload['cursor'] = cursor
            assets = self._request(
                'POST', '/search/metadata', json=payload)['assets']
            for item in assets['items']:
                yield item
            cursor = assets.get('nextCursor')
            if not cursor:
                return


class Immich(PluginBase):
    """Syncs albums and favorites between Elodie and Immich in batch().

    Configured in the [PluginImmich] section of config.ini:

    api_url:
        The API URL of Immich, i.e. https://immich.example.com/api
    api_key:
        An API key of Immich, see the Readme for the permissions it needs.
    external_library_path:
        The folder of the Elodie library as Immich sees it, the import path
        of the external library.
    elodie_library_path:
        The folder of the Elodie library as Elodie sees it. Only needed if it
        is different, i.e. when Immich runs on another computer.
    timeout:
        Seconds to wait for a response of Immich, 30 by default.
    sync_people:
        yes to store the names of the people Immich knows in the photos
        (XMP-iptcExt:PersonInImage), 'no' by default. Names other programs
        wrote are kept. Needs the permission person.read.
    sync_faces:
        yes to also store the boxes of the faces as MWG regions
        (XMP-mwg-rs:RegionInfo), with sync_people, 'no' by default. Regions
        of other programs are kept. Needs the permission face.read.
    sync_archive:
        yes to store which photos are archived in Immich (XMP-elodie:Archived)
        and to archive new photos which have the mark, 'no' by default.
    sync_stacks:
        yes to store the stacks of Immich in the photos (XMP-elodie:Stack, a
        key the photos of a stack share, and XMP-elodie:StackPrimary) and to
        stack new photos which have the same key again, 'no' by default.
        Needs the permissions stack.read and stack.create.
    sync_keywords:
        yes to store albums as the tags Albums/<name> and, with sync_people,
        people as People/<name> in the photos' tag lists, 'no' by default.
    sync_manifest:
        yes to keep the attributes which belong to no file (the birth date,
        visibility and favorite of people; the description, order and cover
        of albums) in .immich-manifest.json in the library and to apply them
        when the plugin creates a person or an album, 'no' by default. Needs
        the permissions person.read and album.update.
    unwritable_sidecars:
        yes to keep the albums, favorite, people, tags and archived mark of
        files ExifTool cannot write (MKV, WebM, AVI, MPG, MPEG, MTS) in
        <file>.xmp, 'no' by default. The sidecar becomes the plugin's own,
        Immich cannot write to it afterwards: edits made in Immich for such
        a file are not kept.
    carry_over_links:
        yes to give the new asset of a file which moved the shared links and
        the stack of the old one, 'no' by default. Needs the permission
        asset.copy.
    sidecar_inbox:
        yes to take the edits Immich writes to <file>.xmp (description,
        position, date, tags) into the files, 'no' by default. Immich needs to
        be able to create these files, see the Readme.
    sidecar_owner:
        The user (name or number) Immich runs as, whose sidecars are taken.
        Required with sidecar_inbox.
    move_on:
        When the plugin moves a file to another folder: 'albums' (the
        default) when its albums change, 'metadata' also when an edit made in
        Immich changes its date or place (needs sidecar_inbox), 'never'.
    max_moves_per_run:
        Most files one run moves for an edit, 0 (the default) for no limit.
    faces_restore_after_minutes:
        Minutes after Immich created an asset until the plugin restores the
        faces of its regions on it (default 60), so that Immich has detected
        the faces by then and a region names a detected face instead of
        adding a second one. 0 restores at once, i.e. without machine
        learning.
    max_writes_per_run:
        Most files one run writes, 0 (the default) for no limit. The files
        left are written by the next runs, so a large change is spread over
        several nights.
    """

    __name__ = 'Immich'

    #: Seconds between saving the state during long runs.
    SAVE_INTERVAL = 60

    #: Seconds until a file which could not be written is tried again.
    RETRY_UNWRITABLE_AFTER = 7 * 24 * 3600

    #: Seconds until the state of an asset which is not in Immich anymore is
    #: removed. Longer than Immich keeps assets in the trash (30 days), it
    #: restores them with their albums, and a search can miss an asset which
    #: changes while it is read.
    FORGET_AFTER = 60 * 24 * 3600

    #: Keys of the plugin database of earlier versions of this plugin.
    OBSOLETE_KEYS = (
        'bootstrap_completed', 'bootstrap_processed_files', 'immich_states',
        'album_membership', 'favorite_state', 'file_moves',
        'last_sync_timestamp', 'last_processed_created_at',
    )

    def __init__(self):
        super(Immich, self).__init__()
        config = self.config_for_plugin
        self.api_url = config.get('api_url')
        self.api_key = config.get('api_key')
        self.external_library_path = self._clean_path(
            config.get('external_library_path'))
        self.elodie_library_path = self._clean_path(
            config.get('elodie_library_path')) or self.external_library_path
        self.timeout = config.get('timeout', '30')
        self.max_writes_per_run = config.get('max_writes_per_run', '0')
        self.sidecar_inbox = self._flag(config.get('sidecar_inbox'))
        self.sync_people = self._flag(config.get('sync_people'))
        self.sync_archive = self._flag(config.get('sync_archive'))
        self.sync_stacks = self._flag(config.get('sync_stacks'))
        self.sync_faces = self._flag(config.get('sync_faces'))
        self.sync_manifest = self._flag(config.get('sync_manifest'))
        self.carry_over_links = self._flag(config.get('carry_over_links'))
        self.unwritable_sidecars = self._flag(
            config.get('unwritable_sidecars'))
        self.sync_keywords = self._flag(config.get('sync_keywords'))
        self.sidecar_owner = config.get('sidecar_owner')
        self.move_on = str(config.get('move_on', 'albums')).lower()
        self.max_moves_per_run = config.get('max_moves_per_run', '0')
        self.faces_restore_after = config.get(
            'faces_restore_after_minutes', '60')
        self.client = None
        if self.api_url and self.api_key and not self.check_config():
            self.client = ImmichApiClient(
                self.api_url, self.api_key, timeout=float(self.timeout))
        self.filesystem = FileSystem()

    @staticmethod
    def _flag(value):
        return str(value or 'no').lower() in ('yes', 'true', '1', 'on')

    def active_fields(self):
        """The fields of the state which are synced, in the order they are
        written."""
        fields = ['albums', 'favorite']
        if self.sync_people:
            fields.append('people')
        if self.sync_faces:
            fields.append('faces')
        if self.sync_archive:
            fields.append('archived')
        if self.sync_stacks:
            fields.append('stack')
        if self.sync_keywords:
            fields.append('keywords')
        return fields

    @staticmethod
    def _clean_path(path):
        if not path:
            return None
        return path.rstrip('/\\') or path

    def check_config(self):
        """Check the configuration.

        :returns: list of errors
        """
        errors = []
        for key in ('api_url', 'api_key', 'external_library_path'):
            if not self.config_for_plugin.get(key):
                errors.append('{} is not set in [PluginImmich]'.format(key))
        try:
            if float(self.timeout) <= 0:
                raise ValueError()
        except ValueError:
            errors.append('timeout must be a number of seconds')
        try:
            if int(self.max_writes_per_run) < 0:
                raise ValueError()
        except ValueError:
            errors.append('max_writes_per_run must be a number, 0 for no '
                          'limit')
        if self.move_on not in ('albums', 'metadata', 'never'):
            errors.append('move_on must be albums, metadata or never')
        if self.move_on == 'metadata' and not self.sidecar_inbox:
            errors.append('move_on=metadata needs sidecar_inbox')
        try:
            if int(self.max_moves_per_run) < 0:
                raise ValueError()
        except ValueError:
            errors.append('max_moves_per_run must be a number, 0 for no '
                          'limit')
        try:
            if int(self.faces_restore_after) < 0:
                raise ValueError()
        except ValueError:
            errors.append('faces_restore_after_minutes must be a number of '
                          'minutes')
        if self.sync_faces and not self.sync_people:
            errors.append('sync_faces needs sync_people')
        if self.sidecar_inbox and self.owner_uid() is None:
            errors.append('sidecar_owner must be a user name or number '
                          'with sidecar_inbox')
        if (self.elodie_library_path and
                not os.path.isdir(self.elodie_library_path)):
            errors.append('The Elodie library {} does not exist'.format(
                self.elodie_library_path))
        return errors

    def owner_uid(self):
        """The number of the user of sidecar_owner, None if it is not set or
        unknown."""
        owner = self.sidecar_owner
        if not owner:
            return None
        if str(owner).isdigit():
            return int(owner)
        try:
            return pwd.getpwnam(owner).pw_uid
        except KeyError:
            return None

    def before(self, file_path, destination_folder):
        pass

    def after(self, file_path, destination_folder, final_file_path, metadata):
        # Imported files are synced by batch() once Immich scanned them.
        pass

    def batch(self):
        """Sync albums and favorites.

        :returns: tuple of whether it succeeded and the number of assets
            which were changed
        """
        errors = self.check_config()
        if errors:
            for error in errors:
                self.display(error)
            return (False, 0)

        lock = self.lock()
        if lock is None:
            self.display('Another sync with Immich is running')
            return (False, 0)
        try:
            return self._batch()
        finally:
            lock.close()

    def _batch(self):
        try:
            version = self.client.get_version()
        except ImmichError as e:
            self.display('Could not connect to Immich: {}'.format(e))
            return (False, 0)
        if version < MINIMUM_IMMICH_VERSION:
            self.display('Immich {} is not supported, 3.2 or later is '
                         'required'.format('.'.join(map(str, version))))
            return (False, 0)

        try:
            return Sync(self).run()
        except Exception as e:
            # Elodie only logs other exceptions of plugins with --debug
            self.display('Immich sync failed: {}'.format(e))
            return (False, 0)

    # Paths
    def to_elodie_path(self, immich_path):
        """Translate the path of an asset in Immich to the path of the file
        in the Elodie library.

        :returns: str or None if it is not in the library
        """
        prefix = self.external_library_path + '/'
        if not immich_path or not immich_path.startswith(prefix):
            return None
        relative_path = immich_path[len(prefix):]
        return os.path.join(self.elodie_library_path,
                            *relative_path.split('/'))

    def lock(self):
        """Lock the sync so only one runs at a time, i.e. when a long first
        run is still running when cron starts the next one.

        :returns: the lock file, closing it releases the lock, or None if
            another sync has the lock
        """
        lock_file = open(self.db.db_file + '.lock', 'a')
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock_file.close()
            return None
        return lock_file

    # State of the plugin database
    def load_state(self):
        try:
            return self.db.get('assets') or {}
        except ValueError:
            # The state can be rebuilt, the first sync of an asset keeps
            #  everything of both sides.
            corrupt_file = self.db.db_file + '.corrupt'
            self.display('The state of the plugin in {} could not be read, it '
                         'was moved to {} and all files are synced '
                         'again'.format(self.db.db_file, corrupt_file))
            if not constants.dry_run:
                os.replace(self.db.db_file, corrupt_file)
                with open(self.db.db_file, 'w') as f:
                    f.write('{}')
            return {}

    def save_state(self, state):
        if constants.dry_run:
            return
        self.db.set('assets', state)
        self.db.set('state_version', STATE_VERSION)
        for key in self.OBSOLETE_KEYS:
            if self.db.get(key) is not None:
                self.db.delete(key)


def get_album_names(album):
    """Split the album of a file into the names of its albums.

    :param str album: Album of the file, i.e. "A;B".
    :returns: list of names, sorted
    """
    if not album:
        return []
    return sorted(set(
        name.strip() for name in str(album).split(ALBUM_SEPARATOR)
        if name.strip()))


#: The baseline has no value for a field, i.e. an entry written before the
#: field was synced. The field is then handled like a new asset's, it is never
#: treated as removed on one side.
UNKNOWN = object()


def merge_albums(baseline, file_value, immich_value):
    """Albums are merged, a removal on either side is kept."""
    file_albums = set(file_value)
    immich_albums = set(immich_value)
    if baseline is UNKNOWN:
        # Nothing is known about earlier changes, keep all albums of both
        #  sides.
        return sorted(file_albums | immich_albums)
    baseline_albums = set(baseline)
    added = (file_albums | immich_albums) - baseline_albums
    removed = ((baseline_albums - file_albums) |
               (baseline_albums - immich_albums))
    return sorted((baseline_albums - removed) | added)


def merge_favorite(baseline, file_value, immich_value):
    """Immich wins when the favorite was changed on both sides."""
    if baseline is UNKNOWN:
        return file_value or immich_value
    if immich_value != baseline:
        return immich_value
    return file_value


def merge_people(ours, file_value, immich_value):
    """The names of Immich go to the file. A name which came from Immich and
    is not there anymore is removed, names other programs wrote stay.

    :param ours: The names which came from Immich at the last run.
    """
    removed = set() if ours is UNKNOWN else set(ours) - set(immich_value)
    return sorted((set(file_value) - removed) | set(immich_value))


def merge_archived(baseline, file_value, immich_value):
    """Immich is the source. The mark of a file which was not synced yet
    archives the photo in Immich."""
    if baseline is UNKNOWN:
        return file_value or immich_value
    return immich_value


def merge_stack(baseline, file_value, immich_value):
    """Immich is the source. The stack of a file which was not synced yet
    and is in no stack in Immich is restored there."""
    if baseline is UNKNOWN:
        return immich_value or file_value
    return immich_value


#: The fields of the state of an asset and how each one is merged. A new field
#: is added here, its entries of earlier versions lack it (see UNKNOWN). The
#: tag trees ('keywords') follow from the other fields, see Sync.sync_asset.
FIELDS = {
    'albums': merge_albums,
    'favorite': merge_favorite,
    'people': merge_people,
    'archived': merge_archived,
    'stack': merge_stack,
}

#: The key of the baseline a field is merged with, where it is not the
#: field's own: the names Immich gave, not all names of the file.
BASELINE_KEYS = {'people': 'people_ours'}

#: The trees of the tags the plugin writes itself.
ALBUM_TREE = 'Albums'
PEOPLE_TREE = 'People'

#: Version of the state saved in the plugin database, for changes of the
#: format which need a step when the state is loaded.
STATE_VERSION = 2


def merge_states(baseline, file_state, immich_state):
    """Merge the state of an asset in the file and in Immich.

    Each state is a dict with a value per field of FIELDS, i.e. 'albums'
    (list of names) and 'favorite' (bool).

    :param dict baseline: The state after the last run or None if the asset
        was not synced before, i.e. a new or moved file. A field the baseline
        lacks is unknown.
    :returns: dict of the merged state
    """
    baseline = baseline or {}
    return {
        name: merge(baseline.get(BASELINE_KEYS.get(name, name), UNKNOWN),
                    file_state[name], immich_state[name])
        for name, merge in FIELDS.items() if name in file_state
    }


#: The fields the plugin can change in Immich. The others (people, tag trees)
#: only go to the files.
IMMICH_WRITABLE_FIELDS = ('albums', 'favorite', 'archived')


def differs_in_immich(immich_state, merged):
    """Whether Immich has to be changed to match the merged state."""
    return any(merged[name] != immich_state[name]
               for name in IMMICH_WRITABLE_FIELDS if name in merged)


def keyword_trees(albums, people, kept_people_tags=()):
    """The tags of the plugin's own trees for albums and people.

    :param kept_people_tags: The People/ tags of the file which stay when the
        people are not synced.
    """
    tags = ['{}/{}'.format(ALBUM_TREE, name) for name in albums]
    if people is None:
        tags += list(kept_people_tags)
    else:
        tags += ['{}/{}'.format(PEOPLE_TREE, name) for name in people]
    return sorted(set(tags))


def is_own_tree_tag(tag):
    return tag.split('/')[0] in (ALBUM_TREE, PEOPLE_TREE)


def file_signature(path):
    """Signature of a file which changes when the file is changed. The change
    time is included since Elodie keeps the modification time when writing
    metadata.
    """
    stat = os.stat(path)
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


class Sync(object):
    """One run of the sync of the Immich plugin."""

    def __init__(self, plugin):
        self.plugin = plugin
        self.client = plugin.client
        self.state = plugin.load_state()
        self.subclasses = MEDIA_CLASSES
        self.fields = plugin.active_fields()
        # Files written in this run, see max_writes_per_run
        self.writes = 0
        self.moves = 0
        self.person_ids = {}
        self.manifest = (manifest_module.load(plugin.elodie_library_path)
                         if plugin.sync_manifest else None)
        # name -> attributes of the albums Immich has, cover as an asset ID
        self.album_attributes = {}
        # asset ID -> path of its file in the library, for covers
        self.paths_by_id = {}
        self.ids_by_path = {}
        # Changes for Immich are collected and applied together:
        #  album name -> set of asset IDs, favorite -> set of asset IDs
        self.album_additions = {}
        self.album_removals = {}
        self.favorites = {True: set(), False: set()}
        self.archived = {True: set(), False: set()}
        # Stacks: asset ID -> [key, primary] in Immich, the key of each
        #  stack the plugin created (Immich gives a new stack a new ID, the
        #  files keep the key they have), key -> asset ID -> (primary, path)
        #  of the assets which have the key, the keys to stack again and the
        #  states saved once that is done
        self.stacks = {}
        self.stack_keys = {}
        self.stack_members = {}
        self.stack_restores = set()
        self.stack_waiting = set()
        self.stack_pending = {}
        self.failed = set()
        # asset ID -> (regions of the plugin to write, size of the image)
        self.face_regions = {}
        self.faces_pending = set()
        self.current_asset_id = None
        # States to save once the changes are applied in Immich
        self.pending = {}
        # Album name -> IDs of the albums with the name, the oldest first
        self.album_ids = {}
        self.counts = {'assets': 0, 'files_changed': 0, 'files_moved': 0,
                       'immich_changed': 0, 'skipped': 0, 'errors': 0,
                       'deferred': 0, 'inbox': 0}

    def log(self, message):
        self.plugin.log(message)

    def library_filter(self, active=True, visibility=('timeline', 'archive')):
        """Filter for the assets of the library.

        :param bool active: Only assets which are not offline, i.e. moved,
            and not in the trash. Immich includes both otherwise.
        :param tuple visibility: i.e. hidden for the videos of Live Photos.
        """
        search_filter = {
            # Immich matches it ignoring case and accents, so it can find
            #  more, to_elodie_path() only accepts the exact folder.
            'originalPath': {
                'startsWith': self.plugin.external_library_path + '/'},
            # Not locked assets and not hidden ones like the video of a Live
            #  Photo which Immich shows with the photo.
            'visibility': {'in': list(visibility)},
        }
        if active:
            search_filter['isOffline'] = {'eq': False}
            search_filter['trashedAt'] = {'eq': None}
        return search_filter

    def run(self):
        # The assets of the user, not the ones of partners which Immich
        #  includes, i.e. a partner's external library of the same folder.
        #  Only what is needed is kept, a library can have hundreds of
        #  thousands.
        user_id = self.client.get_my_user_id()
        assets = {}
        known = set()
        listing = self.client.search_assets(
            self.library_filter(False),
            **({'with_people': True} if 'people' in self.fields else {}))
        for asset in listing:
            if asset.get('ownerId') != user_id:
                continue
            known.add(asset['id'])
            if asset.get('isOffline') or asset.get('isTrashed'):
                continue
            assets[asset['id']] = {
                'id': asset['id'],
                'originalPath': asset['originalPath'],
                'isFavorite': asset.get('isFavorite', False),
                'livePhotoVideoId': asset.get('livePhotoVideoId'),
                'createdAt': asset.get('createdAt'),
                'archived': asset.get('visibility') == 'archive',
                'people': sorted({
                    person['name'] for person in asset.get('people') or []
                    if person.get('name') and not person.get('isHidden')}),
            }
        for asset_id, asset in assets.items():
            relative = os.path.relpath(
                self.plugin.to_elodie_path(asset['originalPath']) or '',
                self.plugin.elodie_library_path)
            if not relative.startswith('..') and relative != '.':
                self.paths_by_id[asset_id] = relative.replace(os.sep, '/')
                self.ids_by_path[relative.replace(os.sep, '/')] = asset_id
        memberships = self.get_album_memberships()
        if 'stack' in self.fields:
            self.get_stacks()
        self.log('{} assets and {} albums in Immich'.format(
            len(assets), len(self.album_ids)))

        if self.plugin.sidecar_inbox:
            self.process_inbox(assets)

        last_save = time.time()
        by_path = sorted(assets, key=lambda i: assets[i]['originalPath'])
        for asset_id in by_path:
            self.counts['assets'] += 1
            try:
                self.sync_asset(assets[asset_id],
                                memberships.get(asset_id, set()))
            except Exception as e:
                # One file must not stop the sync of all others
                self.counts['errors'] += 1
                self.plugin.display('Could not sync {}: {}'.format(
                    assets[asset_id]['originalPath'], e))
            if time.time() - last_save > self.plugin.SAVE_INTERVAL:
                self.apply_immich_changes()
                self.plugin.save_state(self.state)
                last_save = time.time()
                self.plugin.display('{}/{} assets synced'.format(
                    self.counts['assets'], len(assets)))

        self.apply_immich_changes()
        if 'stack' in self.fields:
            self.apply_stacks()
        self.check_pending_moves(assets)
        self.repair_live_photos(assets, user_id)
        # Forget assets which are not in Immich anymore. The state of offline
        #  and trashed assets is kept, Immich restores them with their albums
        #  and favorite when their file is back, i.e. when a file is moved
        #  back to a folder of an album.
        now = time.time()
        for asset_id, state in list(self.state.items()):
            if asset_id in known:
                state.pop('missing_since', None)
            elif now - state.setdefault('missing_since', now) > \
                    self.plugin.FORGET_AFTER:
                del self.state[asset_id]
        self.plugin.save_state(self.state)
        try:
            self.restore_covers()
            self.write_manifest()
        except (ImmichError, OSError) as e:
            self.counts['errors'] += 1
            self.plugin.display('Could not write the manifest: {}'.format(e))

        self.plugin.display(
            'Synced {assets} assets: {files_changed} files changed, '
            '{files_moved} moved, {immich_changed} changed in Immich, '
            '{skipped} skipped, {errors} errors'.format(**self.counts))
        if self.counts['inbox']:
            self.plugin.display('{inbox} edits of Immich written to the '
                                'files'.format(**self.counts))
        if self.counts['deferred']:
            self.plugin.display(
                '{deferred} files are left for the next runs, '
                'max_writes_per_run is {}'.format(
                    self.plugin.max_writes_per_run, **self.counts))
        changed = self.counts['files_changed'] + self.counts['immich_changed']
        return (self.counts['errors'] == 0, changed)

    #: Seconds after which a move whose asset did not appear is reported.
    PENDING_MOVE_ALERT = 7 * 24 * 3600

    def note_moved(self, asset_id, new_path):
        """Remember where a file went, the manifest names covers by path."""
        relative = os.path.relpath(new_path, self.plugin.elodie_library_path)
        self.paths_by_id[asset_id] = relative.replace(os.sep, '/')

    def restore_covers(self):
        """An album whose cover is a file which moved, and so a new asset, gets
        the cover back from the manifest."""
        for name, saved in (self.manifest or {}).get('albums', {}).items():
            attributes = self.album_attributes.get(name)
            cover = self.ids_by_path.get(saved.get('cover'))
            if (attributes is None or not cover or
                    name not in self.album_ids or
                    attributes.get('cover') == cover):
                continue
            try:
                self.client.update_album(self.album_ids[name][0],
                                         albumThumbnailAssetId=cover)
                attributes['cover'] = cover
            except ImmichError as e:
                self.counts['errors'] += 1
                self.plugin.display('Could not restore the cover of album '
                                    '{}: {}'.format(name, e))

    def apply_manifest_to_album(self, name):
        """Give an album the plugin just created its description, order and
        cover from the manifest, i.e. when Immich is rebuilt."""
        saved = (self.manifest or {}).get('albums', {}).get(name)
        album_id = self.album_ids[name][0]
        attributes = {'description': '', 'order': 'desc', 'cover': None}
        if not saved:
            self.album_attributes[name] = attributes
            return
        fields = {}
        if saved.get('description'):
            fields['description'] = saved['description']
        if saved.get('order') in ('asc', 'desc'):
            fields['order'] = saved['order']
        cover = self.ids_by_path.get(saved.get('cover'))
        if cover:
            fields['albumThumbnailAssetId'] = cover
        if fields:
            try:
                self.client.update_album(album_id, **fields)
            except ImmichError as e:
                self.counts['errors'] += 1
                self.plugin.display('Could not restore album {}: {}'.format(
                    name, e))
                return
        attributes.update({'description': fields.get('description', ''),
                           'order': fields.get('order', 'desc'),
                           'cover': cover})
        self.album_attributes[name] = attributes

    def write_manifest(self):
        """Write the manifest of people and albums."""
        if self.manifest is None or constants.dry_run:
            return
        people = None
        if 'people' in self.fields:
            people = {}
            for person in self.client.get_people():
                people[person['name']] = {
                    key: person.get(key) for key in manifest_module.PERSON_KEYS
                    if person.get(key) is not None}
        albums = {}
        for name, attributes in self.album_attributes.items():
            albums[name] = {
                'description': attributes.get('description') or '',
                'order': attributes.get('order') or 'desc',
                'cover': self.paths_by_id.get(attributes.get('cover')),
            }
        current = manifest_module.merge(
            self.manifest, people if people is not None else
            {n: a for n, a in self.manifest['people'].items()}, albums)
        manifest_module.save(self.plugin.elodie_library_path, current)

    def check_pending_moves(self, assets):
        """Forget the moves whose new asset exists, report the others after
        a week, i.e. when Immich does not scan the library.
        """
        pending = self.plugin.db.get('pending_moves') or {}
        if not pending:
            return
        paths = {self.plugin.to_elodie_path(a['originalPath'])
                 for a in assets.values()}
        now = time.time()
        ids = {self.plugin.to_elodie_path(a['originalPath']): a['id']
               for a in assets.values()}
        for path, info in list(pending.items()):
            if path in paths:
                if (self.plugin.carry_over_links and info.get('old_asset') and
                        not constants.dry_run):
                    try:
                        self.client.copy_asset(info['old_asset'], ids[path])
                    except ImmichError as e:
                        self.counts['errors'] += 1
                        self.plugin.display(
                            'Could not give {} the shared links and the stack '
                            'of the old asset: {}'.format(path, e))
                del pending[path]
            elif now - info.get('since', now) > self.PENDING_MOVE_ALERT:
                self.plugin.display(
                    'Immich did not find the moved file {} in {} days, '
                    'is its library scanned?'.format(
                        path, int((now - info['since']) / 86400)))
        if not constants.dry_run:
            self.plugin.db.set('pending_moves', pending)

    def process_inbox(self, assets):
        """Take the edits Immich wrote to sidecars into the files, see
        elodie.plugins.immich.inbox.
        """
        owner_uid = self.plugin.owner_uid()
        journal = inbox.Journal(self.plugin.db.db_file + '.journal')
        rejected = self.plugin.db.get('inbox_rejected') or {}
        refresh = set()
        backups = self.plugin.db.db_file + '.sidecars'
        self.sidecar_backups = backups
        if not constants.dry_run:
            refresh |= self.restore_sidecars(backups)
        for asset_id in sorted(assets, key=lambda i: assets[i]['originalPath']):
            path = self.plugin.to_elodie_path(assets[asset_id]['originalPath'])
            sidecar = inbox.sidecar_path(path) if path else None
            if sidecar is None or not (
                    os.path.lexists(sidecar) or
                    os.path.lexists(sidecar + inbox.WORKING_SUFFIX)):
                continue
            try:
                if self.take_edit(asset_id, path, owner_uid, journal,
                                  rejected):
                    refresh.add(asset_id)
            except Exception as e:
                self.counts['errors'] += 1
                self.plugin.display('Could not take the edit of {}: '
                                    '{}'.format(path, e))
        if refresh:
            try:
                self.client.refresh_metadata(refresh)
            except ImmichError as e:
                # The files are right, Immich reads them at the next scan
                self.counts['errors'] += 1
                self.plugin.display('Could not ask Immich to read {} files '
                                    'again: {}'.format(len(refresh), e))
        if not constants.dry_run:
            self.plugin.db.set('inbox_rejected', rejected)

    def restore_sidecars(self, backups):
        """Put back the sidecars of files which cannot store their metadata
        when Immich deleted them, i.e. when the asset was purged from its
        trash: the original stays, and the sidecar was all it had. Done for
        every copy, the asset may not be in Immich at the moment (it is
        found again by the next scan, which reads the sidecar).

        :returns: set of the IDs of assets which exist already and are to
            read their file again
        """
        refresh = set()
        if not os.path.isdir(backups):
            return refresh
        for folder, _, names in os.walk(backups):
            for name in names:
                if not name.endswith('.xmp'):
                    continue
                relative = os.path.relpath(os.path.join(folder, name),
                                           backups).replace(os.sep, '/')[:-4]
                original = os.path.join(self.plugin.elodie_library_path,
                                        *relative.split('/'))
                sidecar = inbox.sidecar_path(original)
                if not os.path.isfile(original):
                    continue
                if inbox.restore(sidecar, backups, relative):
                    self.plugin.display('Put back the sidecar {} which '
                                        'Immich deleted'.format(sidecar))
                    if relative in self.ids_by_path:
                        refresh.add(self.ids_by_path[relative])
        return refresh

    def take_edit(self, asset_id, path, owner_uid, journal, rejected):
        """Take the edit of one sidecar.

        :returns: bool, True if the file was written
        """
        sidecar = inbox.sidecar_path(path)
        if not constants.dry_run:
            # A run which was interrupted left its sidecar under the working
            #  name
            inbox.give_back(sidecar + inbox.WORKING_SUFFIX, sidecar)
        try:
            info = os.lstat(sidecar)
        except OSError:
            return False
        if info.st_uid == os.getuid() and owner_uid != os.getuid():
            # The plugin's own: one it put back, not an edit of Immich
            return False
        seen = [info.st_size, info.st_mtime_ns]
        if rejected.get(path) == seen:
            return False
        limit = int(self.plugin.max_writes_per_run)
        if limit and self.writes >= limit:
            self.counts['deferred'] += 1
            return False
        media = Base.get_class_by_file(path, self.subclasses)
        destination_before = None
        try:
            if media is None:
                raise inbox.InboxRejected('is next to a file which is not '
                                          'supported')
            if constants.dry_run:
                edit = inbox.read_sidecar(sidecar, owner_uid)
                print('[DRY-RUN][Immich] Would write {} of {}'.format(
                    ', '.join(edit.fields()) or 'nothing', path))
                return True
            taken = inbox.take_sidecar(path, owner_uid)
            if taken is None:
                return False
            edit, working = taken
            if (self.plugin.move_on == 'metadata' and
                    (edit.date is not None or edit.has_position())):
                destination_before = self.destination_of(path, media)
            try:
                fields = inbox.apply_edit(media, edit, journal)
            except Exception:
                # The edit is not lost, it is tried again or reported
                inbox.give_back(working, sidecar)
                raise
        except inbox.InboxRejected as e:
            # The sidecar stays, Immich keeps using it. Reported once.
            if (isinstance(e, inbox.InboxUnstorable) or media is None) and \
                    os.path.lexists(sidecar) and not constants.dry_run:
                relative = os.path.relpath(
                    path, self.plugin.elodie_library_path).replace(os.sep, '/')
                try:
                    inbox.back_up(sidecar, self.sidecar_backups, relative)
                except OSError as backup_error:
                    self.plugin.display('Could not keep a copy of {}: {}'
                                        .format(sidecar, backup_error))
            rejected[path] = seen
            if os.path.lexists(sidecar):
                info = os.lstat(sidecar)
                rejected[path] = [info.st_size, info.st_mtime_ns]
            self.plugin.display('The edit in {} is not taken: {}'.format(
                sidecar, e))
            return False
        os.remove(working)
        rejected.pop(path, None)
        self.writes += 1
        self.counts['inbox'] += 1
        self.update_checksum(path)
        self.log('Took {} of {} from Immich'.format(', '.join(fields), path))
        if destination_before is not None:
            self.move_for_edit(asset_id, path, destination_before)
        return True

    def destination_of(self, path, media):
        """The path Elodie's folder structure gives a file for its metadata
        now, None if it has none."""
        return self.plugin.filesystem.get_destination_path(
            path, self.plugin.elodie_library_path, media.get_metadata())

    def move_for_edit(self, asset_id, path, destination_before):
        """Move a file whose date or place was edited in Immich, if that
        changes the folder it belongs in. Only a change caused by the edit
        moves it: a file which is elsewhere for any other reason stays.
        """
        limit = int(self.plugin.max_moves_per_run)
        if limit and self.moves >= limit:
            self.counts['deferred'] += 1
            return
        media = Base.get_class_by_file(path, self.subclasses)
        destination_after = self.destination_of(path, media)
        filesystem = self.plugin.filesystem
        if (destination_after is None or destination_before is None or
                filesystem.is_same_file(destination_before,
                                        destination_after)):
            return
        video = filesystem.find_live_photo_video(path, media)
        new_path = self.organize(path, video, asset_id)
        if not new_path or new_path == path:
            return
        self.moves += 1
        self.update_checksum(new_path)

    def repair_live_photos(self, assets, user_id):
        """Link the photos of Live Photos to their video again when the video
        was moved. Elodie moves the video with its photo, i.e. to the folder
        of an album. Immich links the moved photo to the video with the same
        ContentIdentifier which it read first, which can be the old one that
        is offline now, and the photo plays no video. gh-474

        Only a link to a video of the library which is offline or in the
        trash is repaired, to the video next to the photo with its name.
        """
        linked = [a for a in assets.values() if a.get('livePhotoVideoId')]
        if not linked:
            return
        videos = {}
        for asset in self.client.search_assets(
                self.library_filter(False, visibility=('hidden',))):
            if asset.get('ownerId') == user_id:
                videos[asset['id']] = asset
        by_name = {}
        for video in videos.values():
            if not video.get('isOffline') and not video.get('isTrashed'):
                name = os.path.splitext(video['originalPath'])[0]
                by_name.setdefault(name, []).append(video['id'])
        for photo in linked:
            # i.e. the video of a Motion Photo is not a file of the library
            current = videos.get(photo['livePhotoVideoId'])
            if (current is None or not (current.get('isOffline') or
                                        current.get('isTrashed'))):
                continue
            candidates = by_name.get(
                os.path.splitext(photo['originalPath'])[0], [])
            if len(candidates) != 1:
                continue
            try:
                self.client.set_live_photo_video(photo['id'], candidates[0])
                self.counts['immich_changed'] += 1
                self.log('Linked {} to its video {}'.format(
                    photo['originalPath'],
                    videos[candidates[0]]['originalPath']))
            except ImmichError as e:
                self.counts['errors'] += 1
                self.plugin.display(
                    'Could not link {} to its video: {}'.format(
                        photo['originalPath'], e))

    def get_album_memberships(self):
        """Get the albums of all assets in the library.

        :returns: dict of asset ID -> set of album names
        """
        memberships = {}
        # Only the albums of the user, albums which others share with them
        #  must not change or move the user's files.
        albums = sorted(self.client.get_albums(owned=True),
                        key=lambda album: album.get('createdAt', ''))
        for album in albums:
            name = album['albumName']
            if not is_album_name_storable(name):
                self.plugin.display(
                    'Album "{}" is not synced, its name cannot be stored in '
                    'a file'.format(name))
                continue
            # Albums with the same name are one album in the file, new
            #  assets are added to the oldest one.
            self.album_ids.setdefault(name, []).append(album['id'])
            self.album_attributes.setdefault(name, {
                'description': album.get('description') or '',
                'order': album.get('order') or 'desc',
                'cover': album.get('albumThumbnailAssetId')})
            if not album.get('assetCount'):
                continue
            # Without the filters for offline and trashed assets: Immich pages
            #  by offset and an asset becoming offline while the pages are
            #  read, i.e. during a scan, would move the next page.
            album_filter = self.library_filter(active=False)
            album_filter['albumIds'] = {'any': [album['id']]}
            for asset in self.client.search_assets(album_filter):
                memberships.setdefault(asset['id'], set()).add(name)
        return memberships

    def sync_asset(self, asset, album_names):
        asset_id = asset['id']
        path = self.plugin.to_elodie_path(asset['originalPath'])
        if path is None or not os.path.isfile(path):
            # i.e. moved by Elodie and not scanned by Immich yet
            self.log('Skipping {}, the file does not exist'.format(
                asset['originalPath']))
            self.counts['skipped'] += 1
            return

        immich_state = {'albums': sorted(album_names),
                        'favorite': bool(asset.get('isFavorite'))}
        if 'people' in self.fields:
            immich_state['people'] = asset['people']
        if 'archived' in self.fields:
            immich_state['archived'] = asset['archived']
        if 'stack' in self.fields:
            immich_state['stack'] = self.stacks.get(asset_id)
        baseline = self.state.get(asset_id)
        media = None
        writable = True
        reported = baseline is not None and not baseline.get('writable', True)
        # A file which could not be written is read and written again after a
        #  while, the failure can have been temporary, i.e. a full disk.
        retry = reported and time.time() >= baseline.get('retry_after', 0)
        restoring = ('faces' in self.fields and (
            baseline is None or baseline.get('faces_pending')))
        known_fields = baseline is not None and not restoring and all(
            name in baseline for name in self.fields)
        if (baseline is not None and not retry and known_fields and
                baseline.get('path') == path and
                baseline.get('signature') == file_signature(path)):
            # The file did not change, it has the state of the last run. A
            #  field the entry lacks, which is switched on since, reads the
            #  file once (and writes it if the field differs). A field which
            #  is not switched on never touches a file.
            file_state = {name: baseline[name] for name in self.fields}
            writable = baseline.get('writable', True)
        else:
            if baseline is not None and not baseline.get('writable', True):
                # The file never had the state of the last run, what is
                #  missing in it was not removed.
                baseline = None
            media = Base.get_class_by_file(path, self.subclasses)
            if not media:
                self.log('Skipping {}, not a supported file'.format(path))
                self.counts['skipped'] += 1
                return
            file_state = self.read_file_state(self.state_media(path, media))

        if restoring and media is not None and not isinstance(media, Video):
            self.restore_faces(asset, media, immich_state)
        merged = merge_states(baseline, file_state, immich_state)
        removed_in_immich = set(file_state['albums']) - set(merged['albums'])
        if baseline is not None and removed_in_immich:
            # A search can miss an asset which changes while it is read, the
            #  albums of the asset tell if it was removed from them.
            immich_state['albums'] = self.get_albums_of_asset(asset_id)
            merged = merge_states(baseline, file_state, immich_state)
        if 'keywords' in self.fields:
            # Follow from albums and people, Immich has nothing of its own
            people = merged.get('people')
            kept = [t for t in file_state['keywords']
                    if t.startswith(PEOPLE_TREE + '/')]
            merged['keywords'] = keyword_trees(merged['albums'], people, kept)
            immich_state['keywords'] = merged['keywords']
        if 'faces' in self.fields:
            if asset_id in self.faces_pending:
                # The people of the regions are still to be restored in
                #  Immich, the regions stay
                merged['faces'] = file_state['faces']
            else:
                merged['faces'] = self.plan_faces(
                    asset_id, path, media, file_state, immich_state)
            immich_state['faces'] = merged['faces']
        new_path = path
        if merged != file_state and writable:
            limit = int(self.plugin.max_writes_per_run)
            if limit and self.writes >= limit:
                # Left for the next run, its state is not saved
                self.counts['deferred'] += 1
                return
            self.writes += 1
            if media is None:
                media = Base.get_class_by_file(path, self.subclasses)
            self.current_asset_id = asset_id
            new_path = self.write_file_state(media, path, file_state, merged)
            if new_path is None:
                self.counts['errors'] += 1
                return
            if new_path is False:
                # i.e. ExifTool cannot change the format
                # Reported once, not at each retry
                message = ('Albums and favorites cannot be stored in {}, '
                           'they are kept in Immich only'.format(path))
                if reported:
                    self.log(message)
                else:
                    self.plugin.display(message)
                writable = False
                new_path = path

        if new_path != path:
            self.note_moved(asset_id, new_path)
            # Immich sees the moved file as a new asset, its albums and
            #  favorite are restored from the file then. The asset becomes
            #  offline, if the file comes back to its path Immich restores
            #  it and its state tells what changed since.
            self.state[asset_id] = {'path': path, 'signature': None}
            self.state[asset_id].update(merged)
            if 'people' in merged:
                self.state[asset_id]['people_ours'] = immich_state['people']
            return

        restack = self.note_stack(asset_id, path, immich_state, merged)
        if differs_in_immich(immich_state, merged):
            self.queue_immich_changes(asset_id, immich_state, merged)
        if constants.dry_run:
            return
        new_state = {'path': path, 'signature': file_signature(path)}
        new_state.update(merged)
        if 'people' in merged:
            # The names which came from Immich, the others are not ours
            new_state['people_ours'] = immich_state['people']
        if asset_id in self.faces_pending:
            new_state['faces_pending'] = True
        if not writable:
            new_state['writable'] = False
            retry_after = baseline.get('retry_after') if baseline else None
            if not retry_after or retry_after <= time.time():
                retry_after = time.time() + self.plugin.RETRY_UNWRITABLE_AFTER
            new_state['retry_after'] = retry_after
        if restack:
            # Saved once the stack is back in Immich
            self.stack_pending[asset_id] = new_state
        elif differs_in_immich(immich_state, merged):
            # Saved once the changes are applied in Immich
            self.pending[asset_id] = new_state
        else:
            self.state[asset_id] = new_state

    def get_stacks(self):
        """Read the stacks of Immich. A stack the plugin created has the key
        the files of its photos have, any other one its ID."""
        saved = self.plugin.db.get('stack_keys') or {}
        for stack in self.client.get_stacks():
            key = saved.get(stack['id'], stack['id'])
            self.stack_keys[stack['id']] = key
            for member in stack.get('assets') or []:
                self.stacks[member['id']] = [
                    key, member['id'] == stack.get('primaryAssetId')]

    def note_stack(self, asset_id, path, immich_state, merged):
        """Remember the key of the stack of an asset.

        :returns: bool, True if the asset is to be stacked again in Immich
        """
        stack = merged.get('stack')
        if stack is None:
            return False
        self.stack_members.setdefault(stack[0], {})[asset_id] = (
            stack[1], path)
        if stack != immich_state.get('stack') and \
                immich_state.get('stack') is None:
            self.stack_restores.add(stack[0])
            self.stack_waiting.add(asset_id)
            return True
        return False

    def apply_stacks(self):
        """Stack the assets of a key again whose files have it, i.e. after a
        rebuild or a move: the one marked as the primary first. A key with
        a single asset in Immich waits for the others."""
        for key in sorted(self.stack_restores):
            members = self.stack_members.get(key, {})
            waiting = [i for i in members if i in self.stack_waiting]
            if len(members) < 2:
                self.log('The stack {} waits for more of its files in '
                         'Immich'.format(key))
                continue
            order = sorted(members, key=lambda i: (not members[i][0],
                                                   members[i][1]))
            try:
                stack = self.client.create_stack(order)
            except ImmichError as e:
                self.counts['errors'] += 1
                self.plugin.display('Could not stack {} again: {}'.format(
                    ', '.join(members[i][1] for i in order), e))
                continue
            if stack:
                self.stack_keys[stack['id']] = key
            self.counts['immich_changed'] += len(waiting)
            self.log('Stacked {} again'.format(
                ', '.join(members[i][1] for i in order)))
            for asset_id in waiting:
                if (asset_id in self.stack_pending and
                        asset_id not in self.failed):
                    self.state[asset_id] = self.stack_pending[asset_id]
        if not constants.dry_run:
            # Only the keys of stacks which exist, a stack created in Immich
            #  is known by its ID
            self.plugin.db.set('stack_keys', {
                stack_id: key for stack_id, key in self.stack_keys.items()
                if key != stack_id})

    def get_albums_of_asset(self, asset_id):
        names = set()
        for album in self.client.get_albums(owned=True, asset_id=asset_id):
            if is_album_name_storable(album['albumName']):
                names.add(album['albumName'])
        return sorted(names)

    def uses_sidecar(self, path):
        """Whether the state of a file is kept in its sidecar: ExifTool cannot
        write the format."""
        return (self.plugin.unwritable_sidecars and
                sidecar_media.is_unwritable(path))

    def state_media(self, path, media):
        """The media object the state of a file is read from."""
        if self.uses_sidecar(path):
            return sidecar_media.open_for_reading(path)
        return media

    def read_file_state(self, media):
        metadata = media.get_metadata() or {}
        # Albums which cannot be synced stay in the file as they are
        albums = [name for name in get_album_names(metadata.get('album'))
                  if is_album_name_storable(name)]
        state = {
            'albums': albums,
            'favorite': metadata.get('rating') == FAVORITE_RATING,
        }
        if 'people' in self.fields:
            state['people'] = sorted(set(media.get_people()))
        if 'archived' in self.fields:
            state['archived'] = media.get_archived()
        if 'stack' in self.fields:
            state['stack'] = media.get_stack()
        if 'keywords' in self.fields:
            state['keywords'] = sorted(
                t for t in media.get_tag_paths() if is_own_tree_tag(t))
        if 'faces' in self.fields:
            state['faces'] = sorted({
                r['Name'] for r in media.get_region_info()[1]
                if r.get('Description') == regions.MARKER and r.get('Name')})
        return state

    def restore_faces(self, asset, media, immich_state):
        """Give the new asset of a moved or rebuilt file the people of the
        regions the plugin wrote: a detected face which the region covers is
        named, a region without one becomes a face of its own. Only done
        once Immich had time to detect the faces.
        """
        asset_id = asset['id']
        self.faces_pending.discard(asset_id)
        size, listed = media.get_region_info()
        mine = [r for r in listed if r.get('Description') == regions.MARKER
                and r.get('Name') and r.get('Area')]
        have = {name.lower() for name in immich_state.get('people', [])}
        missing = [r for r in mine if r['Name'].lower() not in have]
        if not missing or size is None or size != media.get_image_size():
            return
        if self.asset_age_minutes(asset) < int(
                self.plugin.faces_restore_after):
            self.faces_pending.add(asset_id)
            return
        orientation = media.get_orientation()
        # Facial recognition puts most detected faces into people without a
        #  name before this runs; such a face is as free as one without any.
        detected = [f for f in self.client.get_faces(asset_id)
                    if not ((f.get('person') or {}).get('name') or '').strip()]
        named = set()
        for region in missing:
            try:
                person_id = self.person_id(region['Name'])
                box = regions.region_to_face_box(region, size, orientation)
                match = self.covering_face(detected, box)
                if match is not None:
                    detected.remove(match)
                    self.client.name_face(match['id'], person_id)
                else:
                    self.client.create_face(asset_id, person_id, box)
                named.add(region['Name'])
            except ImmichError as e:
                self.counts['errors'] += 1
                self.plugin.display('Could not restore the face of {} on {}: '
                                    '{}'.format(region['Name'],
                                                asset['originalPath'], e))
        if named:
            self.counts['immich_changed'] += 1
            immich_state['people'] = sorted(
                set(immich_state.get('people', [])) | named)

    @staticmethod
    def asset_age_minutes(asset):
        created = asset.get('createdAt')
        if not created:
            return float('inf')
        try:
            moment = datetime.datetime.fromisoformat(
                created.replace('Z', '+00:00'))
        except ValueError:
            return float('inf')
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)
        return (datetime.datetime.now(datetime.timezone.utc) -
                moment).total_seconds() / 60.0

    def person_id(self, name):
        """The ID of the person with a name, created if there is none."""
        key = name.lower()
        if key not in self.person_ids:
            person_id = self.client.find_person(name)
            if person_id is None:
                saved = (self.manifest or {}).get('people', {}).get(name)
                person_id = self.client.create_person(name, {
                    key: saved.get(key) for key in manifest_module.PERSON_KEYS
                } if saved else None)
            self.person_ids[key] = person_id
        return self.person_ids[key]

    @staticmethod
    def covering_face(faces, box):
        """The detected face which more than half of the region covers."""
        width, height, x, y, w, h = box
        area = float(w * h) or 1.0
        for face in faces:
            # Faces are in the pixels of their own image size
            scale_x = width / float(face['imageWidth'] or width)
            scale_y = height / float(face['imageHeight'] or height)
            left = max(x, face['boundingBoxX1'] * scale_x)
            top = max(y, face['boundingBoxY1'] * scale_y)
            right = min(x + w, face['boundingBoxX2'] * scale_x)
            bottom = min(y + h, face['boundingBoxY2'] * scale_y)
            if right > left and bottom > top and (
                    (right - left) * (bottom - top) / area > 0.5):
                return face
        return None

    def plan_faces(self, asset_id, path, media, file_state, immich_state):
        """The names of the faces whose regions the file should have. The
        faces of an asset are only fetched when its people differ from the
        names the plugin wrote regions for.

        :returns: sorted list of names, the file's if nothing is to change
        """
        current = file_state['faces']
        wanted = sorted(set(immich_state['people']))
        if wanted == current:
            return current
        if media is None:
            media = Base.get_class_by_file(path, self.subclasses)
        if media is None or isinstance(media, Video):
            # No standard stores regions of videos
            return current
        size = media.get_image_size()
        stored_size, existing = media.get_region_info()
        if size is None or any(
                not regions.can_preserve(r) for r in existing
                if r.get('Description') != regions.MARKER):
            self.log('The regions of {} cannot be extended'.format(path))
            return current
        if (stored_size is not None and stored_size != size and
                any(r.get('Description') != regions.MARKER
                    for r in existing)):
            # The regions of the other program are not for this image
            self.log('The regions of {} are for another size of the image'
                     .format(path))
            return current
        orientation = media.get_orientation()
        ours = []
        for face in self.client.get_faces(asset_id):
            person = face.get('person') or {}
            name = person.get('name')
            if (not name or person.get('isHidden') or '\n' in name or
                    '\r' in name or not name.strip()):
                continue
            ours.append(regions.face_to_region(face, name.strip(),
                                               orientation))
        self.face_regions[asset_id] = (ours, size)
        return sorted({r['Name'] for r in ours})

    def write_file_state(self, media, path, file_state, merged):
        """Write the merged state to the file and organize it.

        :returns: str path of the file afterwards, None on errors or False
            if the file cannot store it
        """
        changed = [name for name in merged
                   if merged[name] != file_state.get(name)]
        albums_changed = 'albums' in changed
        if constants.dry_run:
            self.counts['files_changed'] += 1
            print('[DRY-RUN][Immich] Would set {} of {}'.format(
                ', '.join('{} {}'.format(n, merged[n]) for n in changed),
                path))
            return path

        self.log('Writing {} to {}'.format(
            ', '.join('{} {}'.format(n, merged[n]) for n in changed), path))
        if self.uses_sidecar(path):
            return self.write_sidecar_state(path, merged, changed,
                                            'albums' in changed)
        # The video of a Live Photo, which Immich hides and shows with its
        #  photo, gets the same albums and favorite and stays next to the
        #  photo. It is looked for before the photo changes. gh-474
        video = self.plugin.filesystem.find_live_photo_video(path, media)
        # One ExifTool call per file, it rewrites the whole file each time
        self.write_state_of_media(media, merged, changed)
        if video:
            self.write_video_state(video, merged, changed)
        # Elodie reports success also when ExifTool cannot write the file
        written = Base.get_class_by_file(path, self.subclasses)
        if not written or self.read_file_state(written) != merged:
            return False
        self.counts['files_changed'] += 1
        self.update_checksum(path)
        if video:
            self.update_checksum(video)
        if not albums_changed or self.plugin.move_on == 'never':
            return path
        return self.organize(path, video, self.current_asset_id)

    def write_sidecar_state(self, path, merged, changed, albums_changed):
        """Write the state into the sidecar of a file ExifTool cannot write
        and organize the file like write_file_state() does.

        :returns: str path of the file afterwards, None on errors or False
            if it could not be stored
        """
        try:
            target = sidecar_media.open_for_writing(path)
        except OSError as e:
            self.plugin.display('Could not write the sidecar of {}: {}'.format(
                path, e))
            return None
        self.write_state_of_media(target, merged, changed, with_faces=False)
        if self.read_file_state(
                sidecar_media.open_for_reading(path)) != merged:
            return False
        self.counts['files_changed'] += 1
        if not albums_changed or self.plugin.move_on == 'never':
            return path
        return self.organize(path, None, self.current_asset_id)

    def note_pending_move(self, asset_id, new_path):
        """Remember a move: Immich sees a new asset, the next runs carry what
        the file holds over to it (and shared links and the stack with
        carry_over_links). The old one is never deleted by the plugin."""
        if not asset_id or constants.dry_run:
            return
        pending = self.plugin.db.get('pending_moves') or {}
        pending[new_path] = {'old_asset': asset_id, 'since': int(time.time())}
        self.plugin.db.set('pending_moves', pending)

    def organize(self, path, video=None, asset_id=None):
        """Move a file to the folder its metadata gives it, with the video of
        its Live Photo.

        :returns: str path of the file afterwards, None on errors
        """
        # The album can be part of the folder, Elodie moves the file there.
        #  Elodie reports it as a failure when the file is there already.
        filesystem = self.plugin.filesystem
        media = Base.get_class_by_file(path, self.subclasses)
        if self.uses_sidecar(path):
            # The album is in the sidecar, not in the file the destination
            #  is computed from
            media.set_metadata(album=sidecar_media.open_for_reading(
                path).get_album())
        metadata = media.get_metadata()
        destination = filesystem.get_destination_path(
            path, self.plugin.elodie_library_path, metadata)
        if destination is None or filesystem.is_same_file(path, destination):
            return path
        new_path = self.plugin.filesystem.process_file(
            path, self.plugin.elodie_library_path, media,
            move=True, allowDuplicate=True)
        if not new_path:
            self.plugin.display('Could not organize {}'.format(path))
            return None
        if new_path != path:
            self.counts['files_moved'] += 1
            self.log('Moved {} to {}'.format(path, new_path))
            self.note_pending_move(asset_id, new_path)
            if (self.uses_sidecar(path) and
                    os.path.isfile(sidecar_media.sidecar_of(new_path)) and
                    os.path.lexists(sidecar_media.sidecar_of(path))):
                # Elodie copied the sidecar along, the old one is left
                os.remove(sidecar_media.sidecar_of(path))
            if video:
                self.move_video(video, new_path)
            directory = os.path.dirname(path)
            self.plugin.filesystem.delete_directory_if_empty(directory)
            self.plugin.filesystem.delete_directory_if_empty(
                os.path.dirname(directory))
        return new_path

    def update_checksum(self, path):
        """Add the checksum of a file which was written to the hash database,
        so that ``elodie.py verify`` does not report it as changed.
        """
        db = Db.shared()
        db.add_hash(db.checksum(path), path)
        db.update_hash_db(periodically=True)

    def write_state_of_media(self, media, merged, changed, with_faces=True):
        """Write the changed fields of the state with one write."""
        media.batch_writes()
        try:
            if 'albums' in changed:
                kept = [name for name in get_album_names(media.get_album())
                        if not is_album_name_storable(name)]
                media.set_album(ALBUM_SEPARATOR.join(
                    sorted(merged['albums'] + kept)))
            if 'favorite' in changed:
                media.set_rating(FAVORITE_RATING if merged['favorite'] else '')
            if 'people' in changed:
                media.set_people(merged['people'])
            if 'archived' in changed:
                media.set_archived(merged['archived'])
            if 'stack' in changed:
                media.set_stack(merged['stack'])
            if 'faces' in changed and with_faces:
                ours, size = self.face_regions.pop(self.current_asset_id)
                existing = media.get_region_info()[1]
                media.set_region_info(regions.struct_argument(
                    regions.merge_regions(existing, ours), *size))
            if 'keywords' in changed:
                # What the file has besides the plugin's trees stays, and
                #  Immich reads only one of the three tag fields, so the tags
                #  of the others are seeded into the list
                own_kept = [t for t in media.get_seeded_tag_paths()
                            if not is_own_tree_tag(t)]
                media.set_tag_paths(own_kept + merged['keywords'])
        finally:
            media.write_batched()

    def write_video_state(self, video, merged, changed):
        """Write the albums and favorite of a photo to the video of its Live
        Photo.
        """
        media = Base.get_class_by_file(video, self.subclasses)
        if not media:
            return
        self.write_state_of_media(media, merged, changed, with_faces=False)

    def move_video(self, video, photo_path):
        """Move the video of a Live Photo next to its photo which moved."""
        filesystem = self.plugin.filesystem
        media = Base.get_class_by_file(video, self.subclasses)
        new_path = filesystem.process_file(
            video, self.plugin.elodie_library_path, media, move=True,
            allowDuplicate=True,
            dest_path=filesystem.get_live_photo_video_path(photo_path, video))
        if not new_path:
            self.plugin.display(
                'Could not move {} next to its photo {}'.format(
                    video, photo_path))
            return
        self.counts['files_moved'] += 1
        self.log('Moved {} to {}'.format(video, new_path))

    def queue_immich_changes(self, asset_id, immich_state, merged):
        self.counts['immich_changed'] += 1
        for name in set(merged['albums']) - set(immich_state['albums']):
            self.album_additions.setdefault(name, set()).add(asset_id)
        for name in set(immich_state['albums']) - set(merged['albums']):
            self.album_removals.setdefault(name, set()).add(asset_id)
        if merged['favorite'] != immich_state['favorite']:
            self.favorites[merged['favorite']].add(asset_id)
        if ('archived' in merged and
                merged['archived'] != immich_state['archived']):
            self.archived[merged['archived']].add(asset_id)

    def apply_immich_changes(self):
        """Apply the collected changes in Immich. The state of an asset is
        only saved when all its changes were applied, otherwise the next run
        would take the missing change for one made in Immich.
        """
        failed = set()
        for name, asset_ids in sorted(self.album_additions.items()):
            try:
                created = name not in self.album_ids
                if created:
                    album = self.client.create_album(name)
                    self.album_ids[name] = [album['id']]
                    self.log('Created album {}'.format(name))
                failed |= self.client.add_assets_to_album(
                    self.album_ids[name][0], asset_ids)
                if created:
                    self.apply_manifest_to_album(name)
            except ImmichError as e:
                self.plugin.display('Could not add {} assets to album {}: '
                                    '{}'.format(len(asset_ids), name, e))
                failed |= asset_ids
        for name, asset_ids in sorted(self.album_removals.items()):
            try:
                # From all albums with the name, the asset can be in any
                for album_id in self.album_ids[name]:
                    failed |= self.client.remove_assets_from_album(
                        album_id, asset_ids)
            except ImmichError as e:
                self.plugin.display('Could not remove {} assets from album '
                                    '{}: {}'.format(len(asset_ids), name, e))
                failed |= asset_ids
        for is_favorite, asset_ids in self.favorites.items():
            if not asset_ids:
                continue
            try:
                self.client.set_favorite(asset_ids, is_favorite)
            except ImmichError as e:
                self.plugin.display('Could not set favorite of {} assets: '
                                    '{}'.format(len(asset_ids), e))
                failed |= asset_ids

        for archived, asset_ids in self.archived.items():
            if not asset_ids:
                continue
            try:
                self.client.set_archived(asset_ids, archived)
            except ImmichError as e:
                self.plugin.display('Could not set archived of {} assets: '
                                    '{}'.format(len(asset_ids), e))
                failed |= asset_ids

        self.counts['errors'] += len(failed)
        self.failed |= failed
        for asset_id, new_state in self.pending.items():
            if asset_id not in failed:
                self.state[asset_id] = new_state
        self.album_additions = {}
        self.album_removals = {}
        self.favorites = {True: set(), False: set()}
        self.archived = {True: set(), False: set()}
        self.pending = {}
