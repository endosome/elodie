# Hello, I'm Elodie
~~ *Your Personal EXIF-based Photo, Video and Audio Assistant* ~~

[![CI](https://github.com/endosome/elodie/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/endosome/elodie/actions/workflows/ci.yml) [![Coverage Status](https://coveralls.io/repos/github/endosome/elodie/badge.svg?branch=main)](https://coveralls.io/github/endosome/elodie?branch=main) [![Scrutinizer Code Quality](https://scrutinizer-ci.com/g/jmathai/elodie/badges/quality-score.png?b=master)](https://scrutinizer-ci.com/g/jmathai/elodie/?branch=master)

<p align="center"><img src ="https://jmathai.s3.amazonaws.com/github/elodie/elodie-folder-anim.gif" /></p>

## Quickstart guide

Getting started takes just a few minutes.

### Check your Python version

Elodie requires Python 3.10 or higher. Check your version by typing `python3 --version`.

### Install ExifTool

Elodie relies on the great [ExifTool library by Phil Harvey](https://exiftool.org/). You'll need to install version 13.49 or higher, older versions write HEIC Motion Photos which Google Photos can't display. Elodie tells you when your version is too old.

Check your version by typing `exiftool -ver`. The packages of many Linux distributions are older, in that case follow the [installation instructions for ExifTool](https://exiftool.org/install.html#Unix).

```
# OSX (uses homebrew, http://brew.sh/)
brew install exiftool

# Linux, when your distribution's package is too old
wget -O Image-ExifTool.tar.gz https://github.com/exiftool/exiftool/archive/refs/tags/13.59.tar.gz
tar -xzf Image-ExifTool.tar.gz
cd exiftool-13.59
perl Makefile.PL
make
sudo make install

# Windows users can install the binary
# https://exiftool.org/install.html
```

### Clone the Elodie repository

You can clone Elodie from GitHub. You'll need `git` installed ([instructions](https://git-scm.com/book/en/v2/Getting-Started-Installing-Git)).

```
git clone https://github.com/jmathai/elodie.git
cd elodie
pip install -r requirements.txt
```

### Give Elodie a test drive

Now that you've got the minimum dependencies installed you can start using Elodie. You'll need a photo, video or audio file and a folder you'd like Elodie to organize them into.

```
# Run these commands from the root of the repository you just cloned.
./elodie.py import --debug --destination="/where/i/want/my/photos/to/go" /where/my/photo/is.jpg
```

### Testing changes safely with dry-run mode

Before running any command that modifies your photos, you can use the `--dry-run` flag to see exactly what Elodie would do without actually making any changes. This is especially useful when organizing large photo collections for the first time.

```
# See what would happen during import without actually copying files
./elodie.py import --dry-run --destination="/where/i/want/my/photos/to/go" /where/my/photos/are

# See what EXIF changes would be made without modifying files  
./elodie.py update --dry-run --location="Las Vegas, NV" /path/to/photo.jpg

# See what plugin operations would run without executing them
./elodie.py batch --dry-run
```

The dry-run mode shows you detailed output of what operations would be performed, letting you verify the organization structure and catch any issues before making actual changes to your photo library.

### Running in Docker

Instead of installing Python and ExifTool you can run Elodie in Docker. Images of releases are published for 64-bit x86 (amd64) and 64-bit ARM (arm64, ARMv8-A and newer, i.e. a NAS or a Raspberry Pi 3 or newer with a 64-bit system) as `ghcr.io/endosome/elodie`, use it instead of `elodie` below. Or build the image in the repository you cloned.

```
docker build -t elodie .
docker run --rm --user "$(id -u):$(id -g)" -e TZ=Europe/Warsaw \
    -v ~/.elodie:/elodie -v ~/Pictures:/photos \
    elodie import --destination /photos/library /photos/new
```

* `--user` makes the files Elodie creates belong to you instead of the user of the image.
* `TZ` should be your time zone. The date of a file without a date in its metadata, or of a video without a GPS position, is in the time zone of the computer, which is UTC in a container.
* `/elodie` keeps the hash and location databases and your `config.ini` (see below), mount a folder there so they are kept. The paths in the hash database are the ones in the container, mount your photos at the same path every time.
* Elodie warns when `/elodie` is not mounted or `TZ` is not set.
* `--trash` moves files to a `.Trash-<user id>` folder in the mounted folder.
* `docker stop` stops Elodie like Ctrl-C. A file which was being copied is not left incomplete in the library, the next import copies it again.
* A MapQuest key can be set with `-e ELODIE_MAPQUEST_KEY=...` instead of `config.ini`.

`docker build --target dev -t elodie-dev .` builds an image with the tests: `docker run --rm elodie-dev pytest elodie/tests -n auto --dist loadgroup`.

The tests do not call the MapQuest API, which is billed, and need no key. `elodie/tests/conftest.py` answers its requests with saved results (`_MQ_REVERSE` and `_MQ_FORWARD`), so a test with a new location needs an entry there. `ELODIE_LIVE_MAPQUEST=1 MAPQUEST_KEY=... pytest ...` uses the real API.

The threads of the import are only used from 8 files on, `ELODIE_TEST_THREADS=1 pytest ...` runs the tests with them. `ELODIE_TEST_TZ=America/New_York` runs them in another time zone. CI does both.

Now you're ready to learn more about Elodie.

<p align="center"><img src ="creative/logo@300x.png" /></p>

## Slowstart guide

[Read a 3 part blog post on why I was created](https://medium.com/vantage/understanding-my-need-for-an-automated-photo-workflow-a2ff95b46f8f#.dmwyjlc57) and how [I can be used with Immich](https://jaisenmathai.com/articles/my-ridiculously-robust-photo-management-system-immich-edition/).

I work tirelessly to make sure your photos are always sorted and organized so you can focus on more important things. By photos I mean JPEG, DNG, NEF and common video and audio files.

You don't love me yet but you will.

I only do 3 things.

* Firstly I organize your existing collection of photos into a customizable folder structure.
* Second I help make it easy for all the photos you haven't taken yet to flow into the exact location they belong.
* Third but not least I promise to do all this without a yucky propietary database that some friends of mine use.

*NOTE: make sure you've installed everything I need before running the commands below. [Instructions](#quickstart-guide) at the top of this page.*

## Let's organize your existing photos

My guess is you've got quite a few photos scattered around. The first thing I'll help you do is to get those photos organized. It doesn't matter if you have hundreds, thousands or tens of thousands of photos; the more the merrier.

Fire up your terminal and run this command which *__copies__* your photos into something a bit more structured.

```
./elodie.py import --destination="/where/i/want/my/photos/to/go" /where/my/photos/are
```

I'm pretty fast but depending on how many photos you have you might want to grab a snack. When you run this command I'll `print` out my work as I go along. If you're bored you can open `/where/i/want/my/photos/to/go` in *Finder* and watch as I effortlessly copy your photos there.

You'll notice that your photos are now organized by date and location. Some photos do not have proper dates or location information in them. I do my best and in the worst case scenario I'll use the earlier of the files access or modified time. Ideally your photos have dates and location in the EXIF so my work is more accurate.

Don't fret if your photos don't have much EXIF information. I'll show you how you can fix them up later on but let's walk before we run.

Back to your photos. When I'm done you should see something like this. Notice that I've renamed your files by adding the date and time they were taken. This helps keep them in chronological order when using most viewing applications. You'll thank me later.

```
├── 2015-06-Jun
│   ├── California
│   │   ├── 2015-06-29_16-34-14-img_3900.jpg
│   │   └── 2015-06-29_17-07-06-img_3901.jpg
│   └── Paris
│       └── 2015-06-30_02-40-43-img_3903.jpg
├── 2015-07-Jul
│   ├── Mountain View
│   │   ├── 2015-07-19_17-16-37-img_9426.jpg
│   │   └── 2015-07-24_19-06-33-img_9432.jpg
└── 2015-09-Sep
│   ├── Unknown Location
    │   ├── 2015-09-27_01-41-38-_dsc8705.dng
    │   └── 2015-09-27_01-41-38-_dsc8705.nef
```

Not too bad, eh? Wait a second, what's *Unknown Location*? If I'm not able to figure out where a photo was taken I'll place it into a folder named *Unknown Location*. This typically happens when photos do not have GPS information in their EXIF. You shouldn't see this for photos taken on a smartphone but it's often the case with digital cameras and SLRs. 

**Important:** If you're importing photos that are missing location or time information in their EXIF, you can specify these during import using `--location` and `--time` options. Note that `--location` will overwrite any existing location data and `--time` will overwrite any existing time data, so only use them when the photos lack this information or when you know the existing EXIF data is incorrect.

```
# For photos missing location data
./elodie.py import --destination="/where/i/want/my/photos/to/go" --location="Las Vegas, NV" /where/my/photos/are

# For photos with incorrect or missing timestamps
./elodie.py import --destination="/where/i/want/my/photos/to/go" --time="2015-06-29 16:30:00" /where/my/photos/are
```

Alternatively, I can help you add GPS information to those photos after importing and get them organized better. Let me show you how.

### Usage Instructions

You can view these instructions on the command line by typing `./elodie.py import --help`, `./elodie.py update --help` or `./elodie.py generate-db --help`.

#### Import photos

```
Usage: elodie.py import [OPTIONS] [PATHS]...

  Import files or directories by reading their EXIF and organizing them
  accordingly.

Options:
  --destination DIRECTORY  Copy imported files into this directory.
                           [required]
  --source DIRECTORY       Import files from this directory, if specified.
  --file PATH              Import this file, if specified.
  --album-from-folder      Use images' folders as their album names.
  --trash                  After copying files, move the old files to the
                           trash.
  --allow-duplicates       Import the file even if it's already been imported.
  --location TEXT          Update the image location. Location should be the
                           name of a place, like "Las Vegas, NV".
  --time TEXT              Update the image time. Time should be in YYYY-mm-dd
                           hh:ii:ss or YYYY-mm-dd format.
  --debug                  Show more verbose debug output.
  --dry-run                Show what would be done without making any changes.
  --exclude-regex TEXT     Regular expression for directories or files to
                           exclude.
  --report FILE            Write the paths of the files imported now (not
                           duplicates) to this file, one per line.
  --workers INTEGER RANGE  Read this many files at the same time. The default
                           is the one of config.ini or up to 4, try 1 on a
                           hard disk, 0 reads one file after the other.
  --help                   Show this message and exit.
```

##### How fast is it?

I read, hash and write up to four files at the same time while I decide about one after the other. The result is the same as without it: the same names, folders, duplicates and order. `verify`, `generate-db` and `folder-albums scan` read several files at the same time too.

Set another number with `--workers`, the environment variable `ELODIE_WORKERS` or in `~/.elodie/config.ini`. More can help with a fast SSD, try 1 if your photos are on a hard disk or a slow network share. 0 turns it off.

```
[Performance]
workers=4
```

While I import, the next files are written to a hidden folder `.elodie-staging-...` in your library and then moved to their place. It is removed at the end. If I'm killed it stays, I remove it on an import after a day.

#### Update photos

```
Usage: elodie.py update [OPTIONS] FILES...

  Update a file's EXIF. Automatically modifies the file's location and file
  name accordingly.

Options:
  --album TEXT     Update the image album.
  --location TEXT  Update the image location. Location should be the name of a
                   place, like "Las Vegas, NV".
  --time TEXT      Update the image time. Time should be in YYYY-mm-dd
                   hh:ii:ss or YYYY-mm-dd format.
  --title TEXT     Update the image title.
  --remove [album|title]
                   Remove the album or the title, can be used twice.
  --debug          Show more verbose debug output.
  --dry-run        Show what would be done without making any changes.
  --help           Show this message and exit.
```

`--remove album` moves the photo to the folder it has without an album, `--remove title` takes the title out of its name.

#### (Re)Generate checksum database

```
Usage: elodie.py generate-db [OPTIONS]

  Regenerate the hash.json database which contains all of the sha256
  signatures of media files. The hash.json file is located at ~/.elodie/.

Options:
  --source DIRECTORY       Source of your photo library.  [required]
  --workers INTEGER RANGE  Read this many files at the same time, see import.
  --help                   Show this message and exit.
```

Importing a photo writes its original name to the copy in your library, so the copy has another checksum than the original. I store the checksum of the original in the copy as well: with a new database, i.e. on another computer, I still know which photos you have imported. For photos imported before I did this I keep the checksums of the originals which are in the current `hash.json`, so don't delete it before you run this. That needs the checksum of the copy in `hash.json` too, which very old versions didn't store (`verify` reports their files as changed). Text files only have the one in `hash.json`.

#### Run batch operations for all plugins

```
Usage: elodie.py batch [OPTIONS]

  Run batch() for all plugins.

Options:
  --debug    Show more verbose debug output.
  --dry-run  Show what would be done without making any changes.
  --help     Show this message and exit.
```

#### Verify library against bit rot / data rot

```
Usage: elodie.py verify [OPTIONS]

  Verify that the files in the library were not changed or damaged since
  they were imported (bit rot).

Options:
  --debug                  Show more verbose debug output.
  --workers INTEGER RANGE  Read this many files at the same time, see import.
  --help                   Show this message and exit.
```

`verify` exits with 1 if a file is missing or changed. Files imported with an earlier version of elodie are reported as changed since only the checksum of their source was stored; `generate-db` stores the checksums of the files in the library instead, but then the source of such a file is no longer recognized as a duplicate.

`import`, `update` and `verify` exit with 1 if a file could not be processed, an error for one file does not stop the others. Files which were imported before (duplicates) are no error. Files in the destination are not imported into it again, so the source can contain the destination.

### Excluding folders and files from being imported

If you have specific folders or files which you would like to prevent from being imported you can provide regular expressions which will be used to match and skip files from being imported.

You can specify an exclusion at run time by using the `--exclude-regex` argument of the `import` command. You can pass multiple `--exclude-regex` arguments and all folder/file paths which match will be (silently) skipped.

If there are certain file or folder paths you *never* want to import then you can also add an `[Exclusions]` section to your `config.ini` file. Similar to the command line argument you can provide multiple exclusions. Here is an example.

```
[Exclusions]
synology_folders=@eaDir
thumbnails=.thumbnails
```

### Files copied by a Mac

On USB drives, SD cards and network shares macOS writes a file named `._<name>` next to each file, i.e. `._IMG_1234.JPG`. It only contains metadata of the file system. Elodie ignores these files when it imports a folder, and with `--trash` it moves them to the trash together with their file.

### Damaged photos

Some photos have a stray byte after their end, i.e. WebP pictures saved by a web site. The picture is complete but ExifTool refuses to write to the file. `import` repairs its copy of such a photo in your library, whatever the source of the photo is, and says so. The source is not changed, and a photo with any other damage is imported as it is and reported. See [docs/repair.md](docs/repair.md).

### Sidecar files

Edits saved by other apps in sidecar files next to a photo, like `.xmp` files from Lightroom or darktable and `.AAE` files from Apple devices, are imported together with the photo. A sidecar belongs to a photo when it is in the same folder and has the same name, ignoring case, either without the photo's extension (`IMG_1234.xmp`) or with it (`IMG_1234.CR3.xmp`). It is renamed to follow the photo's new name, and a sidecar shared by a RAW+JPEG pair is copied next to both.

* With `--trash` or when running `update` the sidecar follows the photo, but only after the photo was imported.
* When the photo was imported before, its sidecar joins the photo's copy in your library if that copy has no sidecar of its kind yet, i.e. edits saved after the import. If it has one, the same sidecar counts as imported and a different one is left in place and reported.
* An existing, different sidecar in your library is never overwritten.
* Sidecars without a photo are left in place.

You can choose the extensions in the `[Sidecars]` section of your `config.ini`. The default is `xmp` and `aae`, and an empty value turns this off.

```
[Sidecars]
extensions=xmp,aae,dop
```

### Apple Live Photos

A Live Photo is a photo and a short video, i.e. `IMG_1234.HEIC` and `IMG_1234.MOV`. The video is imported next to its photo with the same name, whatever its own date and location say, so the two stay together. A video belongs to a photo when it is in the same folder, has the same name ignoring case, is a `.mov` or `.mp4` and has the same `ContentIdentifier` which the iPhone writes to both.

* `update` changes the photo and the video together, also when only one of them is given.
* With `--trash` the photo and the video are only moved to the trash when both are in the library.
* When the name is taken by another Live Photo, i.e. an earlier edit of the same photo, the photo and its video both get the next free name (`-1`).
* When the photo was imported before, the video goes next to it in your library. Also when the video is imported later on its own, i.e. the photos were imported first without the videos.
* When the photo can't be imported, the video stays with it in the source and both are reported as errors, so they are imported together the next time.
* When the photo isn't imported at all (i.e. it is excluded), the video is imported on its own.
* The edited picture of a photo (`IMG_E1234.HEIC`) can have no date, i.e. of a drawing. It gets the date and the location of its original (`IMG_1234.HEIC`) when that is in the same folder.

### Motion Photos and HDR photos

Google and Samsung phones store a Motion Photo as one file, a photo which contains its video (`PXL_…MP.jpg`, or a `.jpg` or `.heic` of a Samsung phone). Ultra HDR photos of Android phones and HDR photos of iPhones contain a second image, a gain map. Elodie writes metadata (i.e. the original name, `--album` or `--time`) with ExifTool, which keeps the video and the gain map, so they are imported like any other photo. This is tested with Motion Photos of Google Pixel and Samsung Galaxy phones in JPEG, HEIC and HEIF and requires ExifTool 13.49 or higher (see above).

### Create your own folder structure

OK, so what if you don't like the folders being named `2015-07-Jul/Mountain View`? No problem!

You can add a custom folder structure by editing your `config.ini` file (which should be placed under `~/.elodie/config.ini`). If you'd like to use a different folder for your configuration file then set an environment variable named `ELODIE_APPLICATION_DIRECTORY` with the fully qualified directory path.

#### Custom folder examples

Sometimes examples are easier to understand than explainations so I'll start there. If you'd like to understand my magic I explain it in more detail below these examples. You customize your folder structure in the `Directory` section of your `config.ini`. For details of the supported formats see [strftime.org](http://strftime.org/)

```
[Directory]
location=%city, %state
year=%Y
full_path=%year/%location
# -> 2015/Sunnyvale, California

location=%city, %state
month=%B
year=%Y
full_path=%year/%month/%location
# -> 2015/December/Sunnyvale, California

location=%city, %state
month=%m
year=%Y
full_path=%year-%month/%location
# -> 2015-12/Sunnyvale, California

location=%country, %city
month=%m
year=%Y
full_path=%year/%month, %location
# -> 2015/12, United States, Sunnyvale

date=%Y
location=%city, %state
custom=%date %album
full_path=%location/%custom
# -> Sunnyvale, California/2015 Birthday Party
```

#### Using fallback folders

There are times when the EXIF needed to correctly name a folder doesn't exist on a photo. I came up with fallback folders to help you deal with situations such as this. Here's how it works.

You can specify a series of folder names by separating them with a `|`. That's a pipe, not an L. Let's look at an example.

```
[Directory]
month=%m
year=%Y
location=%city
full_path=%month/%year/%album|%location|%"Beats me"
```

What this asks me to do is to name the last folder the same as the album I find in EXIF. If I don't find an album in EXIF then I should use the location. If there's no GPS in the EXIf then I should name the last folder `Beats me`.

A fallback which combines placeholders, like `%album - %month`, is only used if all of its placeholders have a value. For example `full_path=%year/%album - %month|%month` results in `2015/Birthday Party - 12` for a photo with an album and in `2015/12` for one without.

Without a fallback the folder of a photo without a location is `Unknown Location`. `%location|"."` or `%location|""` makes no folder for it, i.e. `full_path=%year/%month/%location|"."` results in `2015/12/Sunnyvale` and `2015/12`.

#### How folder customization works

You can construct your folder structure using a combination of the location, dates and camera make/model. Under the `Directory` section of your `config.ini` file you can define placeholder names and assign each a value. For example, `date=%Y-%m` would create a date placeholder with a value of YYYY-MM which would be filled in with the date from the EXIF on the photo.

The placeholders can be used to define the folder structure you'd like to create. The default structure would look like `2015-07-Jul/Mountain View`.

I have some date placeholders you can customize. You can use any of [the standard Python time directives](https://docs.python.org/3/library/datetime.html#strftime-and-strptime-behavior) to customize the date format to your liking.

* `%day` the day the photo was taken.
* `%month` the month the photo was taken.
* `%year` the year the photo was taken.

I have camera make and model placeholders which can be used to include the camera make and model into the folder path.

* `%camera_make` the make of the camera which took the photo.
* `%camera_model` the model of the camera which took the photo.

There is a placeholder for the type of the file, i.e. to keep raw files and videos apart from the photos.

* `%extension` the extension of the file in lower case, i.e. `full_path=%year/%extension` results in `2015/jpg` and `2015/mov`. The video of a Live Photo stays with its photo.

I also have a few built-in location placeholders you can use. Use this to construct the `%location` you use in `full_path`.

* `%city` the name of the city the photo was taken. Requires geolocation data in EXIF.
* `%state` the name of the state the photo was taken. Requires geolocation data in EXIF.
* `%country` the name of the country the photo was taken. Requires geolocation data in EXIF.

In addition to my built-in and date placeholders you can combine them into a single folder name using my complex placeholders.

* `%location` can be used to combine multiple values of `%city`, `%state` and `%country`. For example, `location=%city, %state` would result in folder names like `Sunnyvale, California`.
* `%date` can be used to combine multiple values from [the standard Python time directives](https://docs.python.org/3/library/datetime.html#strftime-and-strptime-behavior). For example, `date=%Y-%m` would result in folder names like `2015-12`.
* `%custom` can be used to combine multiple values from anything else. Think of it as a catch-all when `%location` and `%date` don't meet your needs.

You can also combine placeholders and other text directly in `full_path`. For example, `full_path=%year-%month/%location` or `full_path=%year/%month, %location`. Each placeholder uses the value you assigned to it, like `month=%m`.

#### How file customization works

You can configure how Elodie names your files using placeholders. This works similarly to how folder customization works. The default naming format is what's referred to elsewhere in this document and has many thought through benefits. Using the default will gives you files named like `2015-09-27_01-41-38-_dsc8705.jpg`.


* Minimizes the likelihood of naming conflicts.
* Encodes important EXIF information into the file name.
* Optimizes for sort order when listing in most file and photo viewers.

If you'd like to specify your own naming convention it's recommended you include something that's mostly unique like the time including seconds. You'll need to include a `[File]` section in your `config.ini` file with a name attribute. If a placeholder doesn't have a value then it plus any preceding characters which are not alphabetic are removed.

By default the resulting filename is all lowercased. To change this behavior to uppercasing add capitalization=upper. With capitalization=keep the date, the original name and the title stay as they are, only the extension is lowercased.

```
[File]
date=%Y-%m-%b-%H-%M-%S
name=%date-%original_name-%title.%extension
# -> 2012-05-mar-12-59-30-dsc_1234-my-title.jpg

date=%Y-%m-%b-%H-%M-%S
name=%date-%original_name-%album.%extension
capitalization=upper
# -> 2012-05-MAR-12-59-30-DSC_1234-MY-ALBUM.JPG

date=%Y-%m-%dT%H-%M-%S
name=%date-%original_name-%title.%extension
capitalization=keep
# -> 2012-05-01T12-59-30-DSC_1234-My-Title.jpg
```

`%f` in a date is the fraction of the second in microseconds, i.e. `date=%Y-%m-%d_%H-%M-%S-%f` keeps the photos of a burst in order: `2015-12-05_00-59-26-840000-img_1.jpg`. It is `000000` if the camera did not store it, like for videos.

#### Which date and time are used

Files are named and put in folders by the time they were taken, the same on every computer:

* **Photos** use the time of the camera's clock, as it is stored in the photo. Photos have no time zone, this is how Immich and other photo applications show them too.
* **Videos** use their local time when they have it, i.e. videos of iPhones. Most other videos store their time in UTC, it is converted to the time zone where the video was taken, found from its GPS position. Videos without a GPS position use the time zone of the computer. Some cameras store their local time instead of UTC, their videos are off by the time zone then.
* **Files without a date** use their modification time in the time zone of the computer.

If a camera's clock was wrong, correct the time with `./elodie.py update --time`.

#### Unusual names

A name which is too long for the file system, i.e. with a long title, is shortened. A line break in an album becomes a space. I skip a photo or video when its own name or folder contains a line break, rename it to import it.

#### Files which can't store metadata

ExifTool can't write MP3, FLAC, OGG and Opus audio files and MKV and WebM videos. Elodie reads their dates, but can't store an album, title, location, date or the original file name in them. It reports this when importing or updating them. An album from `--album-from-folder` is then only part of their folder, a later `update` moves them out of it.

### Albums from folders, afterwards

If you imported your photos without `--album-from-folder` and want their folders as albums after all, `./elodie.py folder-albums` finds the photos in your library again and adds the albums without importing or moving anything. See [docs/folder-albums.md](docs/folder-albums.md).

### Reorganize by changing location and dates

If you notice some photos were incorrectly organized you should definitely let me know. In the example above I put two photos into an *Unknown Location* folder because I didn't find GPS information in their EXIF. To fix this I'll help you add GPS information into the photos' EXIF and then I'll reorganize them.

#### Tell me where your photos were taken

Write the region or country behind the city, i.e. "Las Vegas, NV" or "Warsaw, Poland". Without a MapQuest key I don't guess when there is more than one city with the name.
Run the command below if you want to tell me the photos were taken in Las Vegas. You don't have to type all that in though. It's easier to just type `./elodie.py update --location="Las Vegas, NV" ` and select and drag the files from *OS X Finder* into the terminal.

```
./elodie.py update --location="Las Vegas, NV" /where/i/want/my/photos/to/go/2015-09-Sep/Unknown\ Location/2015-09-27_01-41-38-_dsc8705.dng /where/i/want/my/photos/to/go/2015-09-Sep/Unknown\ Location/2015-09-27_01-41-38-_dsc8705.nef
```

You should see this after running that command.

```
└── 2015-09-Sep
│   ├── Las Vegas
    │   ├── 2015-09-27_01-41-38-_dsc8705.dng
    │   └── 2015-09-27_01-41-38-_dsc8705.nef
```

#### Tell me when you took your photos
Run the command below if I got the date wrong when organizing your photos. Similarly to the above command you can drag files from *Finder* into your terminal.

```
./elodie.py update --time="2015-04-15" /where/i/want/my/photos/to/go/2015-09-Sep/Unknown\ Location/2015-09-27_01-41-38-_dsc8705.dng /where/i/want/my/photos/to/go/2015-09-Sep/Unknown\ Location/2015-09-27_01-41-38-_dsc8705.nef
```

That will change the date folder like so.

```
└── 2015-04-Apr
│   ├── Las Vegas
    │   ├── 2015-09-27_01-41-38-_dsc8705.dng
    │   └── 2015-09-27_01-41-38-_dsc8705.nef
```

You can, of course, ask me to change the location and time. I'll happily update the photos and move them around accordingly.

```
./elodie.py update --location="Las Vegas, NV" --time="2015-04-15" /where/i/want/my/photos/to/go/2015-09-Sep/Unknown\ Location/2015-09-27_01-41-38-_dsc8705.dng /where/i/want/my/photos/to/go/2015-09-Sep/Unknown\ Location/2015-09-27_01-41-38-_dsc8705.nef
```

## What about photos I take in the future?

Organizing your existing photos is great. But I'd be lying if I said I was the only one who could help you with that. Unlike other programs I put the same effort into keeping your library organized into the future as I have in getting it organized in the first place.

### Letting me know when you've got more photos to organize

In order to sort new photos that I haven't already organized I need someone to tell me about them. There's no single way to do this. You could use inotify, cron, Automator or my favorite app - Hazel; it doesn't matter.

If you'd like to let me know of a specific photo or group of photos to add to your library you would run one of the following commands. Use fully qualified paths for everything since you won't be running this manually.

```
# I can import a single file into your library.
./elodie.py import --destination="/where/i/want/my/photo/to/go" /full/path/to/file.jpg

# I can also import all the photos from a directory into your library.
./elodie.py import --destination="/where/i/want/my/photo/to/go" /where/my/photos/are
```

## Why not use a database?

Look, it's not that I think databases are evil. One of my friends is a database. It's just that I've been doing this for a long time and I've always used a database for it. In the end they're more trouble than they're worth. I should have listened to my mother when she told me to not date a database.

It's a lot more work to organize photos without a database. No wonder everyone else uses them. But your happiness is my happiness. If a little elbow grease on my part makes you happy then I'm glad to do it.

### A bit on how I do all this without a database

Every photo is essentially a database. So it's more accurate to say I use the thousands of tiny databases you already have and use them to organize your photos.

I'm simple. I put a photo into its proper location. I can update a photo to have the right date or location. The latter triggers the first; creating a nice tidy loop of organizational goodness.

I don't do anything else so don't bother asking.

## EXIF and XMP tags

When I organize photos I look at the embedded metadata. Here are the details of how I determine what information to use in order of precedence.

| Dimension | Fields | Notes |
|---|---|---|
| Date Taken (photo) | EXIF:DateTimeOriginal, EXIF:CreateDate, EXIF:ModifyDate, file created, file modified |   |
| Date Taken (video, audio) | QuickTime:CreationDate, QuickTime:CreateDate, QuickTime:CreationDate-und-US, QuickTime:MediaCreateDate, H264:DateTimeOriginal, file created, file modified |   |
| Location (photo) | EXIF:GPSLatitude/EXIF:GPSLatitudeRef, EXIF:GPSLongitude/EXIF:GPSLongitudeRef  |   |
| Location (video, audio) | XMP:GPSLatitude, Composite:GPSLatitude, XMP:GPSLongitude, Composite:GPSLongitude | Composite tags are read-only |
| Title (photo) | XMP:Title |   |
| Title (video, audio) | XMP:DisplayName |   |
| Album | XMP-xmpDM:Album, XMP:Album | XMP:Album is user defined in `configs/ExifTool_config` for backwards compatability |
| Checksum of the original | XMP:OriginalChecksum | sha256 of the file a photo, video or audio file was imported from, user defined in `configs/ExifTool_config` |
| Camera Make (photo, video) | EXIF:Make, QuickTime:Make |   |
| Camera Model (photo, video) | EXIF:Model, QuickTime:Model |   |

## Deprecated Use of MapQuest

I used to use the MapQuest API to help me organize your photos by location. I've deprecated this feature and will remove support from the code base. If you're already using MapQuest, after the removal of MapQuest support I'll automatically fall back to Exiftool which is the new default. Follow [pull request #518](https://github.com/jmathai/elodie/issues/518) to know when it gets removed.

## Questions, comments or concerns?

The best ways to provide feedback is by opening a [GitHub issue](https://github.com/jmathai/elodie/issues) or emailing me at [jaisen@jmathai.com](mailto:jaisen@jmathai.com).
