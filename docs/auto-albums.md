# Automatic albums (Screenshots)

Elodie can add an album to a file by rule while it imports it, and to the files of a library afterwards. The first rule set is
for screenshots. It is off until `config.ini` has an `[AutoAlbums]` section with `screenshots_album`:

```ini
[AutoAlbums]
screenshots_album=Screenshots
# the following are optional, shown with their defaults
screenshots_tag=yes
screenshots_sizes=640x1136, 750x1334, 1242x2208, 1125x2436, 1170x2532, 1179x2556, 1284x2778, 1290x2796
screenshots_tools=Greenshot, gnome-screenshot, Shutter
screenshots_names=Screenshot_*, Screenshot *, Screenshot-*, Screen Shot *, screenshot-*, screen-shot-*, screenshot-from-*
screenshots_recordings=no
```

A file is a screenshot when one rule matches: `tag` (UserComment is "Screenshot", iOS and macOS), `size` (a PNG without camera data
or a comment whose pixel size is in the list, both orientations), `tool` (a PNG without camera data whose Software names one of
the tools) or `name` (the original file name matches a pattern and there is no camera data). Screen recordings are not matched
(`screenshots_recordings` stays off until there is a reliable signal).

The album is **added** to the albums the file has (`A;B;Screenshots`), never replaces them, and the file gets the marker
`XMP-elodie:AutoAlbums=screenshots-v1`. A file with the marker is not looked at again, so an album taken out of a photo (in
Immich, by the plugin's sync) stays out. A file no rule matches gets no marker. The marker tag is defined in
`configs/ExifTool_config`.

```
elodie.py auto-albums --library <library> [--apply] [--limit N] <paths>
```

lists the files that would get the album (a dry run) or, with `--apply`, gives it to them (at most N per run) and updates the
hash database as `update` does. `--library` is required: the files are organized in it as after an update, and a file outside
it is refused. `elodie.py import --report FILE` writes the paths of the files imported by that run, one per line.
