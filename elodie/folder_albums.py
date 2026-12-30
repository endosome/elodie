"""Albums from the folders of files which were imported before without ``--album-from-folder``.

The originals (or a log of their import) tell in which folders each photo was. The checksum of an original finds its file in
the library: hash.json keeps the checksum of the source of each imported file. Three kinds of files are kept, all outside the
library:

* the inventory, one JSON object per line: ``{"folder": ..., "name": ..., "checksums": [...]}``. The checksums are any of the
  ones hash.json has for the file; an empty list is a file whose place in the library is not known (yet).
* the list, a CSV which the owner edits: which folder becomes which album.
* the journal, one JSON object per line: what was written to which file, for a second run and for undo.
"""
import csv
import io
import json
import os
import re
import unicodedata

from elodie.auto_albums import ALBUM_SEPARATOR, is_album_name_storable, merge_album

LIST_COLUMNS = ('album', 'photos', 'unmatched', 'folder', 'note')

_MONTH = (r'(jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sept?(ember)?|oct(ober)?|nov(ember)?|'
          r'dec(ember)?)')

#: Folder names which say nothing about their photos: cameras, phones, numbers, dumps. The parent names the album then.
GENERIC_FOLDER = re.compile(
    r'^('
    r'_*\d+(_+[a-z]?|[a-z])?|'               # 1, 01, 2019, 010203, 200102__, 200103_a, ____2001
    r'\d{8}-\d{6}|'                          # 20010203-040506
    r'[a-z]|'                                # A to F of a photo library
    r'\d{3}[a-z_][a-z0-9_]{2,7}|'            # 100MSDCF, 101APPLE, 100_PANA
    r'dcim|camera|clip|private|m4root|avchd|stream|bdmv|'
    r'jpe?g|heic|raw|cr2|png|mov|mp4|videos?|'
    r'iphone|.*[-\'\u2019]s iphone|android|'
    r'(\d{6,8}[_ -]*)?(i-?phone|android|camera)?[_ -]*(photos?|pictures|images)([_ -]*\d+)?|'
    r'i-?phone[_ -]?imported ?photos.*|'
    r'photos? .*upload|photos from \d{4}|'
    r'_*(photos?_*)?misc([_ -]?(photos|dcim|new|\d+))*|'
    r'(google[ _-]?(photos|drive)?[ _-]*)?takeout.*|.*[ _-]backup([ _-].*)?|'
    # Dates only: Jul 1, 2001; 23 Feb 2001_2; April2001; dec_2001_jan_2002
    r'(' + _MONTH + r' \d{1,2}, \d{4}|\d{1,2} ' + _MONTH + r' \d{4}|(' + _MONTH + r'[ _-]?\d{4}[ _-]?)+)([_-]\d+)?|'
    + _MONTH + r'_\d{4}_photos|'
    r'(.*[ _-])?camera[ _-]?(roll|mx)([_-]\d+)?|sony_\d+|photo booth library|thmbnl|'
    r'movies|originals?|masters|signal|telegram|whatsapp.*|instagram([ _-]uploads)?|downloads|google[ _-]?(photos|drive).*|'
    r'i?photos? library|(photos_)?misc_(pics|.*\d{4})|\d+_misc.*|(.*\d_.*[_-])?pictures([_-].*)?|'
    r'untitled( album)?|random( pics)?|new folder|to ?be ?organized|'
    r'[a-z]?(?P<key>[a-z])(?P=key){2,}[a-z]{0,3}|'  # fff, aaaab: typed to have any name
    r'test_photos'
    r')$', re.IGNORECASE)

#: What is below such a folder is the storage of a program, its folders are not the ones of a person.
PROGRAM_FOLDER = re.compile(r'\.(photoslibrary|photolibrary|aplibrary|lrdata)$', re.IGNORECASE)


class FolderAlbumsError(Exception):
    """Something the user has to correct, i.e. in the list."""


def normalize_album(name):
    """The album name as it is stored: composed Unicode (macOS decomposes the letters of folder names), no outer spaces."""
    return unicodedata.normalize('NFC', name).strip()


#: What a download of Google Drive, a copy or sorting by name adds to a name.
DOWNLOAD_SUFFIX = re.compile(r'-\d{8}T\d{6}Z(-\d+)*$')
COPY_SUFFIX = re.compile(r'( \(\d+\)|-00\d)$')


def _tidy(part):
    name = DOWNLOAD_SUFFIX.sub('', normalize_album(part))
    return COPY_SUFFIX.sub('', name).strip().lstrip('_').strip()


def suggest_album(folder, ignore=()):
    """The album a folder stands for: its own name or the one of the closest parent which says something.

    :param str folder: relative path, with /
    :param ignore: regular expressions of more names which say nothing, for a whole name in any case
    :returns: str, '' for none
    """
    parts = [part for part in folder.split('/') if part not in ('', '.')]
    for part in parts:
        if PROGRAM_FOLDER.search(part):
            return ''
    for part in reversed(parts):
        name = _tidy(part)
        if name and not GENERIC_FOLDER.match(name) and not any(re.fullmatch(p, name, re.IGNORECASE) for p in ignore):
            return name if is_album_name_storable(name) else ''
    return ''


# --- the inventory

def read_inventory(paths):
    """The records of one or more inventories."""
    for path in paths:
        with open(path, encoding='utf-8', errors='surrogateescape') as handle:
            for number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    yield {'folder': str(record['folder']), 'name': str(record['name']),
                           'checksums': [str(c) for c in record['checksums']]}
                except (ValueError, KeyError, TypeError) as e:
                    raise FolderAlbumsError('%s, line %d is not a record of an inventory: %s' % (path, number, e)) from e


def merge_inventories(paths):
    """The checksums of each original, by (folder, name). A file with a checksum in one inventory and none in another has it."""
    merged = {}
    for record in read_inventory(paths):
        merged.setdefault((record['folder'], record['name']), set()).update(record['checksums'])
    return merged


def write_record(handle, folder, name, checksums):
    # Escaped to ASCII: a name which is not valid UTF-8 survives it
    handle.write(json.dumps({'folder': folder, 'name': name, 'checksums': sorted(checksums)}) + '\n')


# --- the list

def _key(name):
    return re.sub(r'\s+', ' ', normalize_album(name)).casefold()


def _use_one_spelling(albums, known_albums, photos):
    """Suggestions which differ in case or spaces only become one album: the existing one, else the one with the most photos."""
    counts, spelling = {}, {}
    for folder, name in albums.items():
        counts[name] = counts.get(name, 0) + photos.get(folder, 0)
    for name in sorted(counts, key=lambda n: (counts[n], n)):
        spelling[_key(name)] = name
    spelling.update((_key(name), normalize_album(name)) for name in known_albums)
    for folder, name in albums.items():
        if name:
            albums[folder] = spelling[_key(name)]


def build_list(originals, known_albums=(), previous=None, ignore=()):
    """The rows of the list, one per folder.

    :param dict originals: checksums by (folder, name), see merge_inventories()
    :param known_albums: names of the albums there are already, i.e. in Immich
    :param dict previous: album by folder of an edited list, kept
    :param ignore: see suggest_album()
    """
    previous = previous or {}
    matched, unmatched = {}, {}
    for (folder, _), checksums in originals.items():
        counts = matched if checksums else unmatched
        counts[folder] = counts.get(folder, 0) + 1
    folders = sorted(set(matched) | set(unmatched))
    albums = {folder: suggest_album(folder, ignore) for folder in folders if folder not in previous}
    _use_one_spelling(albums, known_albums, matched)
    albums.update((folder, previous[folder]) for folder in folders if folder in previous)
    spellings, places = {}, {}
    for folder, album in albums.items():
        for name in split_albums(album):
            spellings.setdefault(_key(name), set()).add(name)
            places.setdefault(name, set()).add(folder)
    known = {}
    for name in known_albums:
        known.setdefault(_key(name), set()).add(normalize_album(name))
    rows = []
    for folder in folders:
        notes = []
        for name in split_albums(albums[folder]):
            existing = known.get(_key(name), set())
            if name in existing:
                notes.append('joins the existing album')
            elif existing:
                notes.append('an album %s exists' % ' / '.join(sorted(existing)))
            if len(spellings[_key(name)]) > 1:
                notes.append('also spelled %s' % ' / '.join(sorted(spellings[_key(name)] - {name})))
            if len(places[name]) > 1:
                notes.append('%d folders share this album' % len(places[name]))
        if folder not in previous and previous:
            notes.append('new in the list')
        rows.append({'album': albums[folder], 'photos': matched.get(folder, 0), 'unmatched': unmatched.get(folder, 0),
                     'folder': folder, 'note': '; '.join(notes)})
    return rows


def write_list(path, rows, delimiter=','):
    # The signature makes Excel read it as UTF-8
    with open(path, 'w', encoding='utf-8-sig', errors='surrogateescape', newline='') as handle:
        writer = csv.DictWriter(handle, LIST_COLUMNS, delimiter=delimiter)
        writer.writeheader()
        writer.writerows(rows)


def split_albums(value):
    """The albums of a row: more than one is separated by | (Elodie's own separator cannot be part of a name)."""
    names = []
    for part in str(value or '').split('|'):
        name = normalize_album(part)
        if name and name not in names:
            names.append(name)
    return names


def read_list(path):
    """The album column by folder, as edited. Refuses names which cannot be stored, all of them at once."""
    try:
        with open(path, encoding='utf-8-sig', errors='surrogateescape', newline='') as handle:
            content = handle.read()
    except OSError as e:
        raise FolderAlbumsError('Could not read the list: %s' % e) from e
    header = content.split('\n', 1)[0]
    delimiter = max(',;\t', key=header.count)
    reader = csv.DictReader(io.StringIO(content, newline=''), delimiter=delimiter)
    if not reader.fieldnames or 'album' not in reader.fieldnames or 'folder' not in reader.fieldnames:
        raise FolderAlbumsError('%s has no columns "album" and "folder"' % path)
    albums, bad = {}, []
    for row in reader:
        folder = row['folder']
        if folder is None:
            raise FolderAlbumsError('%s, line %d is cut off' % (path, reader.line_num))
        if folder in albums:
            raise FolderAlbumsError('%s has the folder %s twice' % (path, folder))
        albums[folder] = row['album'] or ''
        bad.extend(name for name in split_albums(albums[folder]) if not is_album_name_storable(name))
    if bad:
        raise FolderAlbumsError('Not possible as the name of an album (no ; / or \\): %s' % ', '.join(sorted(set(bad))))
    return albums


# --- what to write

def plan(originals, list_albums, hash_db):
    """The albums of each file of the library.

    :returns: tuple of albums (set) by path of the library, the originals without a file there ((folder, name) list) and
        the folders which are not in the list
    """
    wanted, unmatched, unlisted = {}, [], set()
    for (folder, name), checksums in originals.items():
        if folder not in list_albums:
            unlisted.add(folder)
            continue
        albums = split_albums(list_albums[folder])
        if not albums:
            continue
        paths = {hash_db[checksum] for checksum in checksums if checksum in hash_db}
        if not paths:
            unmatched.append((folder, name))
        for path in paths:
            wanted.setdefault(path, set()).update(albums)
    return wanted, sorted(unmatched), sorted(unlisted)


def add_albums(current, albums):
    """The album value of a file with the albums added; the current one if it has them all."""
    value = current
    for album in sorted(albums):
        value = merge_album(value, album) or value
    return value


def remove_albums(current, albums):
    """The album value of a file without the albums, '' for none left."""
    kept = [part.strip() for part in str(current or '').split(ALBUM_SEPARATOR)]
    return ALBUM_SEPARATOR.join(name for name in kept if name and name not in albums)


class Journal:
    """What was written to which file. A file is known by its checksums: they stay when it is moved.

    ``start`` is written before a file is changed and ``done`` after it, so a file whose write failed or was interrupted is
    done again by the next run. An album which was handled once is not given again: one taken out in Immich since stays out.
    """

    def __init__(self, path):
        self.path = path
        self.handled = {}   # checksum -> albums which are done
        self.added = {}     # checksum -> albums which this command added (or may have, when interrupted)
        if os.path.exists(path):
            self._load()

    def _load(self):
        with open(self.path, encoding='utf-8') as handle:
            lines = handle.read().split('\n')
        for number, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                if number >= len(lines) - 1:
                    # The last line of a run which was cut off, its file was not touched yet. Taken off, the next entry
                    #  would continue it.
                    with open(self.path, 'r+', encoding='utf-8') as handle:
                        handle.truncate(len('\n'.join(lines[:number]).encode('utf-8')) + (1 if number else 0))
                    continue
                raise FolderAlbumsError('%s, line %d is damaged' % (self.path, number + 1)) from None
            self._take(entry)

    def _take(self, entry):
        checksums, albums = entry['checksums'], set(entry['albums'])
        for checksum in checksums:
            handled = self.handled.setdefault(checksum, set())
            added = self.added.setdefault(checksum, set())
            if entry['event'] == 'start':
                added.update(albums)
            elif entry['event'] == 'done':
                handled.update(albums)
            elif entry['event'] == 'undone':
                handled.difference_update(albums)
                added.difference_update(albums)

    def write(self, event, path, checksums, albums, before=None):
        entry = {'event': event, 'path': path, 'checksums': sorted(checksums), 'albums': sorted(albums)}
        if before is not None:
            entry['before'] = before
        with open(self.path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry) + '\n')
            handle.flush()
            os.fsync(handle.fileno())
        self._take(entry)

    def handled_of(self, checksums):
        return set().union(*(self.handled.get(c, set()) for c in checksums))

    def added_of(self, checksums):
        return set().union(*(self.added.get(c, set()) for c in checksums))
