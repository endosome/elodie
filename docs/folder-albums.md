# Albums from folders, afterwards

`elodie.py import --album-from-folder` names an album after the folder of each photo. `elodie.py folder-albums` does the same for files
which were imported **without** it: it finds each original's copy in the library and adds the albums there. Nothing is imported
again, and no file is moved or renamed.

```bash
# 1. The folder and checksum of each original (they are only read). An interrupted scan goes on where it stopped.
./elodie.py folder-albums scan --inventory inventory.jsonl /path/to/originals
# 2. A list of the folders with a suggested album for each. Edit the column "album".
./elodie.py folder-albums list --inventory inventory.jsonl list.csv
# 3. What would change, then the change
./elodie.py folder-albums apply --inventory inventory.jsonl --list list.csv --journal journal.jsonl --library /path/to/library
./elodie.py folder-albums apply --inventory inventory.jsonl --list list.csv --journal journal.jsonl --library /path/to/library --apply
```

## How a file is found

`hash.json` keeps the checksum of the original of each imported file, also when the file was moved or its metadata was written since. An
original with the same content finds the file, and so does each copy which was skipped as a duplicate: the photo gets the albums of all its
folders. An original which was changed since the import has another checksum; it is listed as `Not in the library`, never guessed from its
name.

`scan` and `apply` can run on different computers: copy the inventory and the list to the one with the library. An inventory has one
JSON object per line, `{"folder": "2019/Paris", "name": "IMG_1.JPG", "checksums": ["..."]}`, so one can also be made from the log of an
import. `scan --known` does not read the files which such an inventory has a checksum for.

## The list

* `album`: empty for none, `A|B` for two. A name cannot contain `;`, `/` or `\`.
* `photos`: originals whose checksum is known. `unmatched`: originals an inventory only knows by name.
* The suggestion is the name of the folder. Folders of cameras, phones, dates and numbers (`100MSDCF`, `20010203_iphone_photos`, `01`) take the
  one of their parent, or none. The folders inside an Apple or Lightroom library get none.
  `--ignore REGEX` names more folders which say nothing, i.e. `--ignore 'prints|to sort'`. Leading `_`, ` (2)` and what a Google Drive download adds
  to a name are left out, and names which differ in case only become one album. The list can be applied without editing it.
* `note` says when several folders share an album, when names differ only in case or spaces, and, with `--albums FILE` (one name per line),
  when an album exists already.
* `list --previous EDITED` keeps the albums of an edited list and marks the folders which are new. `--delimiter ';'` is for Excel where the
  decimal separator is a comma. `apply` reads both.

A folder which is not in the list gets no album and is reported.

## What is written

* The album is **added** to `XMP-xmpDM:Album` (`A;B;C`), the albums a file has stay. The modification time stays, `hash.json` gets the new
  checksum, and each file is read again after it was written.
* The file **stays where it is**, also when the album is part of your folder structure. Run `update` on the files if you want them moved.
* The photo and the video of a Live Photo get the same albums.
* Files which cannot store an album (MKV, WebM, AVI, ...) are listed with their albums.
* `--limit N` changes at most N photos per run, `--album NAME` only gives this album.

The **journal** says what was written, before and after each file. A file which was done is not done again, so an album you take out of a
photo later, i.e. in Immich, stays out. A file whose write failed is tried again by the next run. Keep the journal: `undo` needs it.

```bash
./elodie.py folder-albums undo --journal journal.jsonl --library /path/to/library [--album NAME] [--apply]
```

takes out the albums `apply` added. Albums a file had before or got later stay.

## With Immich

The [plugin](../elodie/plugins/immich/Readme.md) carries the albums to Immich at its next run. Run `./elodie.py batch` once **before**
`apply` too, so changes made in Immich are in the files. After an `undo` the photos leave the albums in Immich; an album which is empty then
stays, delete it there.

The inventory, the list and the journal contain the names of your folders. Keep them out of the library and out of public places.
