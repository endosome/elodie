"""Tests of elodie.folder_albums and of the commands of folder-albums."""
import importlib.util
import json
import os
import shutil
import time
from unittest import mock

import pytest
from click.testing import CliRunner

from elodie import constants
from elodie import folder_albums
from elodie.folder_albums import FolderAlbumsError, Journal
from elodie.localstorage import Db
from elodie.media.base import get_all_subclasses
from elodie.media.media import Media
from elodie.plugins.immich.immich import merge_states
from elodie.tests import helper

_spec = importlib.util.spec_from_file_location(
    'elodie_command', os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'elodie.py'))
elodie = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(elodie)


@pytest.mark.parametrize('folder, album', [
    ('Photos 1/Lima 2001', 'Lima 2001'),
    ('Photos 8/Oslo2001/101MSDCF', 'Oslo2001'),
    ('Photos 1/Photos/Peru1999/01', 'Peru1999'),
    ('Mountains/27.Some Peak/010203', '27.Some Peak'),
    ('Trip_01.02_CAM/Photos', 'Trip_01.02_CAM'),
    ('Quito/Quito_01-03.02.2001/iPhone', 'Quito_01-03.02.2001'),
    ('Photos 2/20010203_iphone_photos/200102__', ''),
    ('Photos 3/20010204_iPhone_photos', ''),
    ('Photos 3/iPhone_ImportedPhotos20010205', ''),
    ('Photos 1/____2001/photos_misc_2001', ''),
    ('Pictures/Photos Library.photoslibrary/Masters/2001/02/03/20010203-040506', ''),
    ('Wedding /Photographer ', 'Photographer'),
    ('DCIM/100MSDCF', ''),
    ('Google Photos Takeout 01.02.2001/Photos from 2001', ''),
    ('Photos/Old_phone_backup/Pictures', ''),
    ('Wedding-20010203T040506Z-3-001/Wedding', 'Wedding'),
    ('Trip/Wedding-20010203T040506Z-3-001', 'Wedding'),
    ('Trip/_Photos-20010203T040506Z-3-001', 'Trip'),
    ('Originals/2001/Jul 1, 2001', ''),
    ('Originals/2001/23 Feb 2001_2', ''),
    ('Bergen (March 2001)', 'Bergen (March 2001)'),
    ('___Portraits/April2001', 'Portraits'),
    ('dec_2001_jan_2002', ''),
    ('quito_dec_2001', 'quito_dec_2001'),
    ('Originals/2001/Camera Roll_3', ''),
    ('Lima 2001/Movies', 'Lima 2001'),
    ('Trip - GoPro Movies', 'Trip - GoPro Movies'),
    ('Pictures/hkkkkkk', ''),
    ('Pictures/zzzzzzzyyy', ''),
    ('20010203_MAC_home-Pictures', ''),
    ('Villa (2)', 'Villa'),
    ('Archive/Porto 2001-001', 'Porto 2001'),
    ('Archive/Untitled Album-001', 'Archive'),
    ('Photos 1/iPhoto Library/Originals/2001/Jul 1, 2001', ''),
    ('photos_misc_mar_2001', ''),
    ('Mimi', 'Mimi'),
    ('May', 'May'),
    ('Marta', 'Marta'),
    ('Mariusz 2001', 'Mariusz 2001'),
    ('Bad;name', ''),
    ('', ''),
    ('Go\u0301ry', 'G\u00f3ry'),
])
def test_suggest_album(folder, album):
    assert folder_albums.suggest_album(folder) == album


def test_suggestions_ignore_names_and_use_one_spelling():
    assert folder_albums.suggest_album('Wedding/Prints', ['prints']) == 'Wedding'
    assert folder_albums.suggest_album('Wedding/Prints 2', ['prints']) == 'Prints 2'
    originals = {('A/Cats', 'a.jpg'): {'1'}, ('A/Cats', 'b.jpg'): {'2'}, ('B/cats', 'c.jpg'): {'3'}, ('C/TRIP', 'd.jpg'): {'4'}}
    rows = {r['folder']: r['album'] for r in folder_albums.build_list(originals, ['Trip'])}
    assert rows == {'A/Cats': 'Cats', 'B/cats': 'Cats', 'C/TRIP': 'Trip'}
    rows = {r['folder']: r['album'] for r in folder_albums.build_list(originals, previous={'B/cats': 'mine'}, ignore=['cats'])}
    assert rows['A/Cats'] == '' and rows['B/cats'] == 'mine'


def test_add_and_remove_albums():
    assert folder_albums.add_albums(None, {'B', 'A'}) == 'A;B'
    assert folder_albums.add_albums('Screenshots', {'A', 'Screenshots'}) == 'Screenshots;A'
    assert folder_albums.add_albums('A;B', {'A'}) == 'A;B'
    assert folder_albums.remove_albums('Screenshots;A;Later', {'A'}) == 'Screenshots;Later'
    assert folder_albums.remove_albums('A', {'A'}) == ''


def test_list_survives_editing(tmp_path):
    originals = {('X/Trip', 'a.jpg'): {'1'}, ('Y/Trip', 'b.jpg'): {'2'}, ('Z/trip', 'c.jpg'): set(),
                 ('Wedding, "big" ', 'd.jpg'): {'3'}}
    rows = {r['folder']: r for r in folder_albums.build_list(originals, ['Trip'])}
    assert rows['X/Trip']['photos'] == 1 and rows['Z/trip']['unmatched'] == 1
    assert 'joins the existing album' in rows['X/Trip']['note']
    assert '3 folders share this album' in rows['X/Trip']['note']
    assert rows['Z/trip']['album'] == 'Trip'
    edited = {r['folder']: r for r in folder_albums.build_list(originals, ['Trip'], previous={'Z/trip': 'trip'})}
    assert 'an album Trip exists' in edited['Z/trip']['note'] and 'also spelled Trip' in edited['Z/trip']['note']

    for delimiter in ',;':
        path = str(tmp_path / ('list%d.csv' % ord(delimiter)))
        rows['X/Trip']['album'] = ' Trip | Summer '
        folder_albums.write_list(path, rows.values(), delimiter)
        read = folder_albums.read_list(path)
        assert set(read) == {folder for folder, _ in originals}
        assert folder_albums.split_albums(read['X/Trip']) == ['Trip', 'Summer']
    again = {r['folder']: r['album'] for r in folder_albums.build_list(originals, previous=dict(read, **{'Y/Trip': ''}))}
    assert again['Y/Trip'] == ''


def test_list_refuses_impossible_names_and_broken_files(tmp_path):
    path = tmp_path / 'list.csv'
    path.write_text('album,folder\na/b,X\n"c;d",Y\n')
    with pytest.raises(FolderAlbumsError, match='a/b, c;d'):
        folder_albums.read_list(str(path))
    path.write_text('album,folder\nA,X\nB,X\n')
    with pytest.raises(FolderAlbumsError, match='twice'):
        folder_albums.read_list(str(path))
    path.write_text('name\nA\n')
    with pytest.raises(FolderAlbumsError, match='columns'):
        folder_albums.read_list(str(path))


def test_plan_gives_a_duplicate_every_album():
    originals = {('A', '1.jpg'): {'x'}, ('B', '1.jpg'): {'x'}, ('C', '2.jpg'): {'gone'}, ('Off', '3.jpg'): {'y'},
                 ('New', '4.jpg'): {'y'}}
    wanted, unmatched, unlisted = folder_albums.plan(
        originals, {'A': 'A', 'B': 'B', 'C': 'C', 'Off': ''}, {'x': '/l/1.jpg', 'y': '/l/3.jpg'})
    assert wanted == {'/l/1.jpg': {'A', 'B'}}
    assert unmatched == [('C', '2.jpg')]
    assert unlisted == ['New']


def test_journal_of_an_interrupted_run(tmp_path):
    path = str(tmp_path / 'journal')
    journal = Journal(path)
    journal.write('start', '/l/1', {'x'}, {'A'}, before=None)
    # Cut off after the start: not handled, so it is done again, but undo knows it
    journal = Journal(path)
    assert journal.handled_of({'x'}) == set() and journal.added_of({'x'}) == {'A'}
    journal.write('done', '/l/1', {'x', 'x2'}, {'A'})
    with open(path, 'a') as handle:
        handle.write('{"event": "sta')
    journal = Journal(path)
    assert journal.handled_of({'x2'}) == {'A'}
    journal.write('undone', '/l/1', {'x', 'x2'}, {'A'})
    journal = Journal(path)
    assert journal.handled_of({'x'}) == set() and journal.added_of({'x'}) == set()
    lines = open(path).read().splitlines()
    lines[0] = '{broken'
    with open(path, 'w') as handle:
        handle.write('\n'.join(lines) + '\n')
    with pytest.raises(FolderAlbumsError, match='line 1'):
        Journal(path)


# --- the commands, with ExifTool on real files

class Library(object):
    """Originals in folders, imported without their folders as albums, as the first import was."""

    def __init__(self, tmp_path):
        self.originals = str(tmp_path / 'originals')
        self.library = str(tmp_path / 'library')
        self.inventory = str(tmp_path / 'inventory.jsonl')
        self.list = str(tmp_path / 'list.csv')
        self.journal = str(tmp_path / 'journal.jsonl')
        os.makedirs(self.library)
        self.add('plain.jpg', 'Photos 1/Paris/a.jpg')
        shutil.copyfile(self.path('Photos 1/Paris/a.jpg'), self.path('Best of/copy.jpg', True))
        self.add('no-exif.jpg', 'Rome/100MSDCF/b.jpg')
        os.utime(self.path('Rome/100MSDCF/b.jpg'), (1500000000, 1500000000))

    def path(self, relative, create=False):
        path = os.path.join(self.originals, relative)
        if create:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def add(self, asset, relative):
        shutil.copyfile(helper.get_file(asset), self.path(relative, True))

    def add_asset(self, asset, relative):
        # It is not in git and downloaded if no other test did it before
        shutil.copyfile(helper.get_asset(asset), self.path(relative, True))

    def run(self, *args, **kwargs):
        result = CliRunner().invoke(elodie.main, args)
        Db.reset_shared()
        assert result.exit_code == kwargs.get('code', 0), result.output
        return result.output

    def prepare(self):
        self.run('import', '--destination', self.library, self.originals)
        self.run('folder-albums', 'scan', '--inventory', self.inventory, self.originals)
        self.run('folder-albums', 'list', '--inventory', self.inventory, self.list)

    def apply(self, *args, **kwargs):
        return self.run('folder-albums', 'apply', '--inventory', self.inventory, '--list', self.list,
                        '--journal', self.journal, '--library', self.library, *args, **kwargs)

    def undo(self, *args):
        return self.run('folder-albums', 'undo', '--journal', self.journal, '--library', self.library, *args)

    def files(self):
        return sorted(os.path.join(d, f) for d, _, names in os.walk(self.library) for f in names)

    def album(self, end):
        path, = [f for f in self.files() if f.endswith(end)]
        return Media.get_class_by_file(path, get_all_subclasses()).get_album()

    def set_album(self, end, value):
        path, = [f for f in self.files() if f.endswith(end)]
        assert Media.get_class_by_file(path, get_all_subclasses()).set_album(value)


@pytest.fixture
def library(tmp_path):
    with mock.patch.object(constants, 'application_directory', lambda: str(tmp_path / 'app')):
        os.makedirs(str(tmp_path / 'app'))
        Db.reset_shared()
        yield Library(tmp_path)
        Db.reset_shared()


def test_apply_adds_the_albums_in_place(library):
    library.prepare()
    files = library.files()
    assert len(files) == 2
    name = [f for f in files if f.endswith('.jpg') and '-b' in f][0]
    before = {f: (os.stat(f).st_mtime_ns, open(f, 'rb').read()) for f in files}

    assert 'Would change 2 photos' in library.apply()
    assert {f: (os.stat(f).st_mtime_ns, open(f, 'rb').read()) for f in files} == before
    assert not os.path.exists(library.journal)

    # The computer has another time zone than at the import: a file without a date would get another name now
    with mock.patch.dict(os.environ, {'TZ': 'Pacific/Auckland'}):
        time.tzset()
        try:
            library.apply('--apply')
        finally:
            os.environ.pop('TZ')
            time.tzset()
    time.tzset()
    assert library.files() == files
    assert {f: os.stat(f).st_mtime_ns for f in files} == {f: before[f][0] for f in files}
    assert library.album(_photo(library)) == 'Best of;Paris'
    assert Media.get_class_by_file(name, get_all_subclasses()).get_album() == 'Rome'
    library.run('verify')
    # The originals are still known as duplicates
    assert 'Duplicate' in library.run('import', '--destination', library.library, library.originals)
    assert library.files() == files


def _photo(library):
    """The photo which was in two folders, named after the copy which was imported first."""
    return '-a.jpg' if any(f.endswith('-a.jpg') for f in library.files()) else 'copy.jpg'


def test_apply_again_keeps_a_removed_album_out_and_undo_keeps_later_ones(library):
    library.prepare()
    photo = _photo(library)
    library.set_album(photo, 'Screenshots')
    library.apply('--apply')
    assert library.album(photo) == 'Screenshots;Best of;Paris'

    # In Immich: Paris is taken out, Later is added, the sync writes both
    library.set_album(photo, 'Best of;Later;Screenshots')
    assert 'Changed 0 photos' in library.apply('--apply')
    assert library.album(photo) == 'Best of;Later;Screenshots'

    assert 'Would change 2 files' in library.undo()
    assert library.album(photo) == 'Best of;Later;Screenshots'
    library.undo('--apply')
    assert library.album(photo) == 'Later;Screenshots'
    assert library.album('-b.jpg') is None
    assert 'Changed 0 files' in library.undo('--apply')
    library.run('verify')


def test_an_album_the_file_had_before_is_not_undone(library):
    library.prepare()
    photo = _photo(library)
    library.set_album(photo, 'Paris')
    library.apply('--apply')
    library.undo('--apply')
    assert library.album(photo) == 'Paris'


def test_apply_limit_and_one_album(library):
    library.prepare()
    assert 'limit was reached' in library.apply('--apply', '--limit', '1')
    assert 'Changed 1 photos' in library.apply('--apply', '--limit', '1')
    library.undo('--apply', '--album', 'Rome')
    assert library.album('-b.jpg') is None and library.album(_photo(library)) == 'Best of;Paris'
    library.undo('--apply')
    library.apply('--apply', '--album', 'Rome')
    assert library.album('-b.jpg') == 'Rome' and library.album(_photo(library)) is None
    library.apply('--album', 'Nowhere', code=1)


def test_a_failed_write_is_reported_and_done_by_the_next_run(library):
    library.prepare()
    with mock.patch('elodie.media.media.Media.set_album', return_value=False):
        assert '2 errors' in library.apply('--apply', code=1)
    assert 'Changed 2 photos' in library.apply('--apply')


def test_missing_files_are_listed(library):
    library.prepare()
    os.remove([f for f in library.files() if f.endswith('-b.jpg')][0])
    library.add('with-gps.jpg', 'Paris/never-imported.jpg')
    library.run('folder-albums', 'scan', '--inventory', library.inventory, library.originals)
    os.remove(library.list)
    library.run('folder-albums', 'list', '--inventory', library.inventory, library.list)
    output = library.apply('--apply')
    assert 'Gone: ' in output and 'Not in the library: Paris/never-imported.jpg' in output


def test_scan_goes_on_and_skips_what_a_log_knows(library, tmp_path):
    known = tmp_path / 'log.jsonl'
    known.write_text(json.dumps({'folder': 'Best of', 'name': 'copy.jpg', 'checksums': ['x']}) + '\n' +
                     json.dumps({'folder': 'Rome/100MSDCF', 'name': 'b.jpg', 'checksums': []}) + '\n')
    scan = ['folder-albums', 'scan', '--inventory', library.inventory, '--known', str(known), library.originals]
    assert 'Read 2 files, 1 were known' in library.run(*scan)
    assert 'Read 0 files, 3 were known' in library.run(*scan)


def test_live_photo_video_gets_the_albums_of_its_photo(library):
    library.add_asset('live-photo-apple-iphone-15.heic', 'Rome/IMG_1.HEIC')
    library.add_asset('live-photo-apple-iphone-15.mov', 'Rome/IMG_1.MOV')
    library.prepare()
    # Only the video is known, i.e. its photo was not found again
    records = [json.loads(line) for line in open(library.inventory)]
    with open(library.inventory, 'w') as handle:
        for record in records:
            if record['name'] != 'IMG_1.HEIC':
                handle.write(json.dumps(record) + '\n')
    files = library.files()
    library.apply('--apply')
    assert library.files() == files
    assert library.album('.heic') == 'Rome' and library.album('.mov') == 'Rome'
    library.undo('--apply')
    assert library.album('.heic') is None and library.album('.mov') is None


def test_a_file_which_cannot_store_an_album_is_listed(library):
    library.prepare()
    path = os.path.join(library.library, 'clip.mkv')
    with open(path, 'wb') as handle:
        handle.write(b'\x1aE\xdf\xa3')
    Db.shared().add_hash('mkv', path)
    Db.reset_shared()
    with open(library.inventory, 'a') as handle:
        folder_albums.write_record(handle, 'Best of', 'clip.mkv', ['mkv'])
    assert 'add it by hand: %s: Best of' % path in library.apply('--apply')


def test_the_sync_carries_an_album_added_in_the_file_to_immich():
    baseline = {'albums': ['Screenshots'], 'favorite': False}
    in_file = {'albums': ['Paris', 'Screenshots'], 'favorite': False}
    # Changed on both sides: Screenshots was taken out in Immich and Family added
    in_immich = {'albums': ['Family'], 'favorite': False}
    assert merge_states(baseline, in_file, baseline)['albums'] == ['Paris', 'Screenshots']
    assert merge_states(baseline, in_file, in_immich)['albums'] == ['Family', 'Paris']
