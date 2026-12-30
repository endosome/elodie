"""
The manifest of what Immich holds about people and albums which belongs to no
single file: the birth date, visibility and favorite of a person; the
description, order and cover of an album. It is ``.immich-manifest.json`` in
the root of the library (hidden, so Immich does not scan it), written
atomically at the end of every run.

It is applied when the plugin creates a person or an album, so a rebuild of
Immich needs no special step: an empty Immich, a scan and a run bring the
people (from the regions and names in the files) and the albums (from the
albums in the files) back with their attributes. The people and albums of the
manifest which Immich lacks are kept for MISSING_FOR seconds, so that a run on
an empty Immich does not erase what the next one restores.
"""
import json
import os
import tempfile
import time

NAME = '.immich-manifest.json'
VERSION = 1
#: Seconds the entries Immich does not have are kept.
MISSING_FOR = 60 * 24 * 3600
PERSON_KEYS = ('birthDate', 'isHidden', 'isFavorite', 'color')
ALBUM_KEYS = ('description', 'order', 'cover')


def path_of(library):
    return os.path.join(library, NAME)


def load(library):
    """The manifest of a library, empty if there is none or it is unusable."""
    try:
        with open(path_of(library), encoding='utf-8') as f:
            data = json.load(f)
        if data.get('version') != VERSION:
            raise ValueError('version')
        return {'people': dict(data.get('people') or {}),
                'albums': dict(data.get('albums') or {})}
    except (OSError, ValueError, AttributeError):
        return {'people': {}, 'albums': {}}


def merge(old, people, albums, now=None):
    """The manifest after a run.

    :param dict old: The manifest which was loaded.
    :param dict people: Name -> attributes of the people Immich has now.
    :param dict albums: Name -> attributes of its albums.
    """
    now = now or time.time()
    result = {}
    for kind, current in (('people', people), ('albums', albums)):
        merged = {name: dict(attributes) for name, attributes in
                  current.items()}
        for name, attributes in old[kind].items():
            if name in merged:
                continue
            since = attributes.get('missingSince', now)
            if now - since <= MISSING_FOR:
                kept = dict(attributes)
                kept['missingSince'] = since
                merged[name] = kept
        result[kind] = merged
    return result


def save(library, manifest):
    """Write the manifest atomically."""
    data = {'version': VERSION, 'people': manifest['people'],
            'albums': manifest['albums']}
    handle, temporary = tempfile.mkstemp(dir=library, prefix='.manifest-')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1, sort_keys=True, ensure_ascii=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path_of(library))
    except BaseException:
        if os.path.exists(temporary):
            os.remove(temporary)
        raise
