# Immich Plugin

This plugin keeps albums and favorites in sync between your Elodie library and [Immich](https://immich.app), which shows the library as an [external library](https://docs.immich.app/guides/external-library). You can organize your photos in Immich's UI while:

* all albums and favorites are **stored in the photos themselves**,
* Elodie remains the **organizer of your folders**,
* moving files does not lose their albums or favorites in Immich.

## Requirements

* Immich 3.2 or later.
* The Elodie library added to Immich as an external library.
* The requirements of the plugin:

```bash
pip install -r elodie/plugins/immich/requirements.txt
```

## Configuration

Add the following to your `config.ini` file:

```ini
[Plugins]
plugins=Immich

[PluginImmich]
api_url=https://immich.example.com/api
api_key=your_immich_api_key
external_library_path=/path/to/your/library/in/immich
```

* **api_url**: The API URL of Immich, it ends with `/api`.
* **api_key**: An [API key](https://docs.immich.app/features/command-line-interface#obtain-the-api-key) of the Immich user who owns the external library. It needs these permissions: `album.read`, `album.create`, `albumAsset.create`, `albumAsset.delete`, `asset.read`, `asset.update` and `user.read`. With `sidecar_inbox` it also needs `job.create`, with `sync_faces` `face.read`, `face.create`, `face.update`, `person.read` and `person.create`, with `sync_stacks` `stack.read` and `stack.create`.
* **external_library_path**: The folder of your Elodie library as Immich sees it, the import path of the external library.
* **elodie_library_path** (optional): The folder of your Elodie library as Elodie sees it. It's only needed when it differs from `external_library_path`, i.e. when Immich runs in Docker or on another computer. For example `external_library_path=/mnt/photos` and `elodie_library_path=/home/me/photos`.
* **sync_people**, **sync_faces**, **sync_archive**, **sync_stacks**, **sync_keywords** (optional): `yes` to store more in the files, `no` by default (see below). Switching one on reads each file once, writes it if the field differs, and counts against `max_writes_per_run`, so run `./elodie.py batch --dry-run` first.
* **sidecar_inbox**, **sidecar_owner** (optional): see "Edits made in Immich".
* **sync_manifest** (optional): `yes` to keep what belongs to no single file in `.immich-manifest.json` in the library: the birth date, visibility and favorite of people, the description, order and cover of albums (needs `person.read` and `album.update`). It is written at the end of every run and applied when the plugin creates a person or an album, so a rebuild needs nothing special, see "Rebuilding Immich". The covers are named by path.
* **unwritable_sidecars** (optional): `yes` to keep the albums, favorite, people, tags and archived mark of files ExifTool cannot write (MKV, WebM, AVI, MPG, MPEG, MTS) in `<file>.xmp`, the sidecar Immich reads, so they survive a rebuild like those of other files. The sidecar becomes the plugin's own (a copy of Immich's, with its edits): Immich cannot write to it any more, so an edit made in Immich for such a file is not kept. The file moves to its album's folder with its sidecar. `no` by default.
* **move_on** (optional): `albums` (the default), `metadata` or `never`. The plugin moves a file to another folder when its albums change (`albums`), also when an edit made in Immich changes its date or place and so its folder or name (`metadata`, needs `sidecar_inbox`), or never. A move only follows from the edit: a file which is elsewhere for another reason stays. **max_moves_per_run** (optional) limits those moves, 0 for no limit.
* **faces_restore_after_minutes** (optional): 60 by default, see "Moves".
* **timeout** (optional): Seconds to wait for a response of Immich, 30 by default.
* **max_writes_per_run** (optional): The most files one run writes, 0 (the default) for no limit. The files left are written by the next runs, so a large change is spread over several nights. A file ExifTool cannot write (i.e. MKV) is tried again after 7 days.

## Usage

Run the sync whenever you like, i.e. with cron:

```bash
./elodie.py batch
```

Add `--dry-run` to see what would change without changing anything, and `--debug` for details. It exits with 1 when the sync failed, i.e. for cron to report it.

Immich only notices new and moved files when it scans the external library. Set up a scan schedule or enable watching the library for changes in Immich's settings. Files which Immich did not scan yet are synced by a later run.

## How it works

Each run compares three states of every photo: the one Elodie and Immich had after the last run, the photo now and Immich now.

* **Changed in Immich**: the change is written to the photo. When an album changes, Elodie moves the photo to the folder of its album, like `elodie.py update --album` does.
* **Changed in the photo**, i.e. with `elodie.py update` or when importing: the change is applied in Immich.
* **Changed on both sides**: the album changes of both sides are kept and Immich wins for the favorite.
* **A photo seen for the first time**, including every photo on the first run and every moved photo: the albums and favorites of both sides are kept.

Immich sees a moved file as a new photo. Since its albums and favorite are stored in the photo, they are restored in Immich on the next run after Immich scanned it.

A photo is only read again when its file changed since the last run, so runs on large libraries are fast after the first one. A long first run can be stopped, the next run continues where it stopped. Only one sync runs at a time, one started meanwhile, i.e. by cron, stops with an error.

The state of the last run is stored in `plugins/immich.json` in Elodie's application directory. If it can't be read, i.e. after a crash, it's moved aside and the next run syncs all photos like the first run, without losing albums or favorites.

### Albums

Albums are stored in `XMP-xmpDM:Album`, the album Elodie uses. Immich lets a photo be in several albums, they are stored separated by `;`, i.e. `Summer;Family`. That's also the name of the folder when your folders include the album.

Only your own albums are synced. Albums which other users share with you, even when they contain your photos, don't change your photos.

Album names which can't be a folder name are not synced: names containing `;`, `/` or `\`, `.`, `..` and names starting or ending with a space. Such albums stay as they are in Immich and in the photos. Immich albums with the same name are one album for the plugin, photos are added to the oldest one.

### Favorites

A favorite in Immich is a rating of 5 in the photo (`XMP:Rating`). Removing the favorite removes the rating.

### People, archive, stacks and tags (optional)

* `sync_people`: the names of the people Immich knows (not hidden, with a name) are stored in `XMP-iptcExt:PersonInImage`. Names another program wrote stay; a name which came from Immich and is gone there is removed. Immich's own import of faces from files stays switched off, it would duplicate the faces.
* `sync_faces` (with `sync_people`; needs the permission `face.read`): the boxes of the faces are stored as Metadata Working Group regions (`XMP-mwg-rs:RegionInfo`), relative to the image as it is stored (Immich rotates regions by the EXIF orientation when it reads them, so the plugin applies the inverse). The plugin marks its regions with the description `elodie-immich` and only replaces those; regions of other programs stay, and when they were written for another size of the image or hold fields the plugin cannot copy, no region is written. Videos get no regions. The faces of an asset are fetched only when its named people differ from the regions written.
* `sync_archive`: an archived photo gets `XMP-elodie:Archived`; Immich wins afterwards. A new file which has the mark (i.e. after a rebuild) is archived in Immich.
* `sync_stacks` (needs the permissions `stack.read` and `stack.create`): the photos of a stack get `XMP-elodie:Stack`, a key they share, and the one shown for the stack `XMP-elodie:StackPrimary`; Immich wins afterwards (a new primary, a photo taken out of its stack). New files which have a key and are in no stack in Immich (i.e. after a rebuild or a move) are stacked again with the photos of the same key, the primary first, once at least two of them are in Immich; until then they wait. The key is the ID of the stack in Immich when the plugin first stores it; a stack the plugin creates again gets a new ID, and the plugin remembers which key it stands for, so the files are not written again.
* `sync_keywords`: albums are stored as the tags `Albums/<name>` and, with `sync_people`, people as `People/<name>` in `XMP-digiKam:TagsList` (which Immich reads first), `XMP-lr:HierarchicalSubject` and `XMP-dc:Subject`. Tags the file already has stay and are copied into the list, since Immich reads only one of the three fields.

### Moves

Immich cannot keep an asset when its file's path changes: the moved file is a new asset, the old one goes offline. The state kept in the files comes back on the new asset at the next run after Immich scanned it: albums, favorite and archive (as always), and with `sync_faces` the faces: a region the plugin wrote becomes the face of its person on the new asset. A face which Immich detected where the region is (more than half of the region) is named, any other region is added as a face of its own, and a missing person is created. This waits `faces_restore_after_minutes` after Immich created the asset, so that its face detection has run; use 0 without machine learning. Moves which Immich did not pick up after 7 days are reported.

Lost for good on a move: comments and likes of the asset, its place in memories, shared links, stacks (unless `sync_stacks` or `carry_over_links` is on), non-destructive edits, unnamed face clusters and duplicate decisions.

### Rebuilding Immich

The files hold what is worth keeping, so Immich can be deleted and created again: add the library as an external library, let Immich scan it, and run `./elodie.py batch`. Descriptions, places, dates and tags come back when Immich reads the files; albums, favorites and archived photos from the plugin's fields, and with `sync_stacks` the stacks; the people and their faces from the names and regions (a person is created, the face is added where the region is, after `faces_restore_after_minutes`); with `sync_manifest` also the birth dates and the other attributes of people and the description, order and cover of albums. Not in the files: comments and likes, memories, shared links, stacks (without `sync_stacks`), non-destructive edits, unnamed face clusters, duplicate decisions. Immich's own import of faces from files stays off: with it on, every metadata read would add each named face a second time.

### Live Photos

Immich shows an Apple Live Photo as its photo and hides its video. The video gets the albums and the favorite of its photo and moves with it to the folder of an album, like `./elodie.py update` does. After a Live Photo was moved, Immich sometimes links the photo to its old video which is offline then, and the photo plays no video. The next run links it to the moved video again.

### Edits made in Immich (the sidecar inbox)

Immich writes an edit of a description, position, date or tag list to `<file>.xmp` next to the original, with only the edited properties. On a library Immich can only read, that write fails and Immich takes the edit back within seconds. With `sidecar_inbox=yes` the plugin takes these sidecars as an inbox, which only works when Immich may create `.xmp` files in the library folders (and nothing else, see below):

1. The sidecar is renamed to `<file>.xmp.elodie-inbox`, so an edit arriving meanwhile starts a new sidecar.
2. The values before and after are recorded in `plugins/immich.json.journal` in Elodie's application directory, one JSON object per line, so a mistaken edit can be undone.
3. The values are written to the photo or video in one ExifTool call and read back. The description goes to `XMP:Description` and `ImageDescription` (`QuickTime:Description` for videos), the position to the EXIF GPS tags (XMP and `QuickTime:GPSCoordinates` for videos), the date to `DateTimeOriginal` and `CreateDate` with the UTC offset (`QuickTime:CreationDate` for videos), the tags to `TagsList`, `HierarchicalSubject` and `Subject`. `ModifyDate` is not changed.
4. The sidecar is deleted and Immich is asked to read the file again.

The file wins: there is no merge. The tags `Albums/...` and `People/...` belong to the plugin, they are kept as they are in the file and never taken from Immich. Ratings in a sidecar are ignored.

A sidecar is treated as untrusted. It is only taken when it is a regular file with one link, owned by `sidecar_owner`, smaller than 64 KB, and holds only the tags Immich writes. Anything else stays where it is, and the plugin reports it once. For a file ExifTool cannot write (MKV, WebM, AVI, MPG, MTS) the sidecar is the only place with Immich's edits, and Immich deletes the sidecar it wrote when the asset is purged from its trash (the original stays): the plugin keeps a copy in `plugins/immich.json.sidecars/` of Elodie's application directory and puts it back (owned by the plugin's user, so Immich cannot delete it again, and it cannot rewrite it either: delete it to let Immich write again) when it is gone. The files are not moved when their date or position changes.

For Immich to create the sidecars without being able to change the photos, the folders must be owned by the user of Elodie, have the sticky bit and give the Immich user `rwx` through an access ACL entry, without a default entry. Then it can create, rewrite and delete its own `.xmp` files, and cannot append to, truncate, rename or delete an original. In Docker, mount the library writable for Immich and consider an AppArmor profile which only allows `.xmp` files. Without the sticky bit, Immich can delete originals when it empties its trash.

## Limitations

* Albums and favorites are synced by the plugin. Immich reads descriptions, locations and dates from the photos when it scans them, and edits made in Immich reach the photos through the sidecar inbox only.
* Some formats can't store albums and favorites, i.e. MKV and WebM videos which ExifTool can't change. Their albums and favorites are only kept in Immich.
* When you change the album of a photo with Elodie before a run synced a change made in Immich, the change made in Immich is lost. Run `./elodie.py batch` before updating photos with Elodie.
* Only your photos and videos in the external library are synced, not the ones uploaded to Immich or the ones of a partner who shares theirs with you.
* Photos in Immich's trash are not synced until they are restored.

## Testing

The tests in `elodie/tests/plugins/immich/immich_integration_test.py` run against a real Immich in Docker, see `elodie/tests/plugins/immich/server`:

```bash
cd elodie/tests/plugins/immich/server
export IMMICH_TEST_LIBRARY_PATH=$(mktemp -d)
docker compose up -d --wait
eval "$(python setup.py)"
cd -
pytest elodie/tests/plugins/immich
```

Set `IMMICH_VERSION` to test another release of Immich, i.e. `release` for the latest one.
