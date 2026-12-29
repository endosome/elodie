# Repairing damaged photos

ExifTool refuses to write to a photo whose container is damaged, so the photo gets no original name and no albums, even when its picture is
complete. `elodie.py import` repairs the copy in the library and writes the metadata again. The source is never changed, and it is still
found as a duplicate when it is imported again.

A repair is only made when it loses nothing:

* The file is a WebP whose parts end exactly where its header says, followed by at most 64 stray bytes. Only these bytes are removed, every
  other byte stays the same. They are printed, so the original could be put together again.
* ExifTool can write to the result, which is tried on a temporary copy first.

Everything else is imported as it is, with the message `... is damaged and was imported as it is, its metadata cannot be written`: truncated
photos, a damaged picture, damaged EXIF data, and other formats. MKV, WebM, AVI, MPG and MTS files are not damaged, ExifTool cannot write to
these formats at all.

## Photos which are in the library already

```
./elodie.py repair --library /path/to/library /path/to/library
./elodie.py repair --library /path/to/library --backup /path/to/damaged --apply /path/to/library/2020/photo.webp
```

The first command is a dry run, the second one repairs the file and keeps the damaged one in the `--backup` directory. Names, folders and
modification times stay.
