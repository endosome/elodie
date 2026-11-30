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

import os
import pwd
import time

import requests

from elodie import constants
from elodie.filesystem import FileSystem
from elodie.localstorage import Db
from elodie.plugins.immich import inbox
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

    def search_assets(self, search_filter):
        """Search for assets, following all pages of the results.

        :param dict search_filter: A SearchFilter of the Immich API.
        :returns: generator of asset dicts
        """
        cursor = None
        while True:
            payload = {'filter': search_filter, 'size': self.PAGE_SIZE}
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
    sidecar_inbox:
        yes to take the edits Immich writes to <file>.xmp (description,
        position, date, tags) into the files, 'no' by default. Immich needs to
        be able to create these files, see the Readme.
    sidecar_owner:
        The user (name or number) Immich runs as, whose sidecars are taken.
        Required with sidecar_inbox.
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
        self.sidecar_inbox = str(config.get('sidecar_inbox', 'no')).lower() \
            in ('yes', 'true', '1', 'on')
        self.sidecar_owner = config.get('sidecar_owner')
        self.client = None
        if self.api_url and self.api_key and not self.check_config():
            self.client = ImmichApiClient(
                self.api_url, self.api_key, timeout=float(self.timeout))
        self.filesystem = FileSystem()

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


#: The fields of the state of an asset and how each one is merged. A new field
#: is added here, its entries of earlier versions lack it (see UNKNOWN).
FIELDS = {
    'albums': merge_albums,
    'favorite': merge_favorite,
}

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
        name: merge(baseline.get(name, UNKNOWN), file_state[name],
                    immich_state[name])
        for name, merge in FIELDS.items()
    }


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
        # Files written in this run, see max_writes_per_run
        self.writes = 0
        # Changes for Immich are collected and applied together:
        #  album name -> set of asset IDs, favorite -> set of asset IDs
        self.album_additions = {}
        self.album_removals = {}
        self.favorites = {True: set(), False: set()}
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
        for asset in self.client.search_assets(self.library_filter(False)):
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
            }
        memberships = self.get_album_memberships()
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

    def process_inbox(self, assets):
        """Take the edits Immich wrote to sidecars into the files, see
        elodie.plugins.immich.inbox.
        """
        owner_uid = self.plugin.owner_uid()
        journal = inbox.Journal(self.plugin.db.db_file + '.journal')
        rejected = self.plugin.db.get('inbox_rejected') or {}
        refresh = set()
        for asset_id in sorted(assets, key=lambda i: assets[i]['originalPath']):
            path = self.plugin.to_elodie_path(assets[asset_id]['originalPath'])
            sidecar = inbox.sidecar_path(path) if path else None
            if sidecar is None or not (
                    os.path.lexists(sidecar) or
                    os.path.lexists(sidecar + inbox.WORKING_SUFFIX)):
                continue
            try:
                if self.take_edit(path, owner_uid, journal, rejected):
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

    def take_edit(self, path, owner_uid, journal, rejected):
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
        seen = [info.st_size, info.st_mtime_ns]
        if rejected.get(path) == seen:
            return False
        limit = int(self.plugin.max_writes_per_run)
        if limit and self.writes >= limit:
            self.counts['deferred'] += 1
            return False
        media = Base.get_class_by_file(path, self.subclasses)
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
            try:
                fields = inbox.apply_edit(media, edit, journal)
            except Exception:
                # The edit is not lost, it is tried again or reported
                inbox.give_back(working, sidecar)
                raise
        except inbox.InboxRejected as e:
            # The sidecar stays, Immich keeps using it. Reported once.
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
        return True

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
        baseline = self.state.get(asset_id)
        media = None
        writable = True
        reported = baseline is not None and not baseline.get('writable', True)
        # A file which could not be written is read and written again after a
        #  while, the failure can have been temporary, i.e. a full disk.
        retry = reported and time.time() >= baseline.get('retry_after', 0)
        if (baseline is not None and not retry and
                baseline.get('path') == path and
                baseline.get('signature') == file_signature(path)):
            # The file did not change, it has the state of the last run
            # A field the entry lacks was not synced yet: the file is taken
            #  to agree with Immich, so that no file is read or written just
            #  because the plugin learned a new field.
            file_state = {name: baseline.get(name, immich_state[name])
                          for name in FIELDS}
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
            file_state = self.read_file_state(media)

        merged = merge_states(baseline, file_state, immich_state)
        removed_in_immich = set(file_state['albums']) - set(merged['albums'])
        if baseline is not None and removed_in_immich:
            # A search can miss an asset which changes while it is read, the
            #  albums of the asset tell if it was removed from them.
            immich_state['albums'] = self.get_albums_of_asset(asset_id)
            merged = merge_states(baseline, file_state, immich_state)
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
            # Immich sees the moved file as a new asset, its albums and
            #  favorite are restored from the file then. The asset becomes
            #  offline, if the file comes back to its path Immich restores
            #  it and its state tells what changed since.
            self.state[asset_id] = {'path': path, 'signature': None}
            self.state[asset_id].update(merged)
            return

        if merged != immich_state:
            self.queue_immich_changes(asset_id, immich_state, merged)
        if constants.dry_run:
            return
        new_state = {'path': path, 'signature': file_signature(path)}
        new_state.update(merged)
        if not writable:
            new_state['writable'] = False
            retry_after = baseline.get('retry_after') if baseline else None
            if not retry_after or retry_after <= time.time():
                retry_after = time.time() + self.plugin.RETRY_UNWRITABLE_AFTER
            new_state['retry_after'] = retry_after
        if merged != immich_state:
            # Saved once the changes are applied in Immich
            self.pending[asset_id] = new_state
        else:
            self.state[asset_id] = new_state

    def get_albums_of_asset(self, asset_id):
        names = set()
        for album in self.client.get_albums(owned=True, asset_id=asset_id):
            if is_album_name_storable(album['albumName']):
                names.add(album['albumName'])
        return sorted(names)

    def read_file_state(self, media):
        metadata = media.get_metadata() or {}
        # Albums which cannot be synced stay in the file as they are
        albums = [name for name in get_album_names(metadata.get('album'))
                  if is_album_name_storable(name)]
        return {
            'albums': albums,
            'favorite': metadata.get('rating') == FAVORITE_RATING,
        }

    def write_file_state(self, media, path, file_state, merged):
        """Write the merged state to the file and organize it.

        :returns: str path of the file afterwards, None on errors or False
            if the file cannot store it
        """
        albums_changed = merged['albums'] != file_state['albums']
        favorite_changed = merged['favorite'] != file_state['favorite']
        if constants.dry_run:
            self.counts['files_changed'] += 1
            print('[DRY-RUN][Immich] Would set albums {} and favorite {} '
                  'of {}'.format(merged['albums'], merged['favorite'], path))
            return path

        self.log('Writing albums {} and favorite {} to {}'.format(
            merged['albums'], merged['favorite'], path))
        # The video of a Live Photo, which Immich hides and shows with its
        #  photo, gets the same albums and favorite and stays next to the
        #  photo. It is looked for before the photo changes. gh-474
        video = self.plugin.filesystem.find_live_photo_video(path, media)
        # One ExifTool call per file, it rewrites the whole file each time
        self.write_state_of_media(media, merged, albums_changed,
                                  favorite_changed)
        if video:
            self.write_video_state(video, merged, albums_changed,
                                   favorite_changed)
        # Elodie reports success also when ExifTool cannot write the file
        written = Base.get_class_by_file(path, self.subclasses)
        if not written or self.read_file_state(written) != merged:
            return False
        self.counts['files_changed'] += 1
        self.update_checksum(path)
        if video:
            self.update_checksum(video)
        if not albums_changed:
            return path

        # The album can be part of the folder, Elodie moves the file there.
        #  Elodie reports it as a failure when the file is there already.
        filesystem = self.plugin.filesystem
        media = Base.get_class_by_file(path, self.subclasses)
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

    def write_state_of_media(self, media, merged, albums_changed,
                             favorite_changed):
        """Write the changed fields of the state with one write."""
        media.batch_writes()
        try:
            if albums_changed:
                kept = [name for name in get_album_names(media.get_album())
                        if not is_album_name_storable(name)]
                media.set_album(ALBUM_SEPARATOR.join(
                    sorted(merged['albums'] + kept)))
            if favorite_changed:
                media.set_rating(FAVORITE_RATING if merged['favorite'] else '')
        finally:
            media.write_batched()

    def write_video_state(self, video, merged, albums_changed,
                          favorite_changed):
        """Write the albums and favorite of a photo to the video of its Live
        Photo.
        """
        media = Base.get_class_by_file(video, self.subclasses)
        if not media:
            return
        self.write_state_of_media(media, merged, albums_changed,
                                  favorite_changed)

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

    def apply_immich_changes(self):
        """Apply the collected changes in Immich. The state of an asset is
        only saved when all its changes were applied, otherwise the next run
        would take the missing change for one made in Immich.
        """
        failed = set()
        for name, asset_ids in sorted(self.album_additions.items()):
            try:
                if name not in self.album_ids:
                    album = self.client.create_album(name)
                    self.album_ids[name] = [album['id']]
                    self.log('Created album {}'.format(name))
                failed |= self.client.add_assets_to_album(
                    self.album_ids[name][0], asset_ids)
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

        self.counts['errors'] += len(failed)
        for asset_id, new_state in self.pending.items():
            if asset_id not in failed:
                self.state[asset_id] = new_state
        self.album_additions = {}
        self.album_removals = {}
        self.favorites = {True: set(), False: set()}
        self.pending = {}
