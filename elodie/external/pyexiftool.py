# -*- coding: utf-8 -*-
# PyExifTool <http://github.com/smarnach/pyexiftool>
# Copyright 2012 Sven Marnach. Enhancements by Leo Broska

# This file is part of PyExifTool.
#
# PyExifTool is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# PyExifTool is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with PyExifTool.  If not, see <http://www.gnu.org/licenses/>.

"""
PyExifTool is a Python library to communicate with an instance of Phil
Harvey's excellent ExifTool_ command-line application.  The library
provides the class :py:class:`ExifTool` that runs the command-line
tool in batch mode and features methods to send commands to that
program, including methods to extract meta-information from one or
more image files.  Since ``exiftool`` is run in batch mode, only a
single instance needs to be launched and can be reused for many
queries.  This is much more efficient than launching a separate
process for every single query.

.. _ExifTool: http://www.sno.phy.queensu.ca/~phil/exiftool/

The source code can be checked out from the github repository with

::

    git clone git://github.com/smarnach/pyexiftool.git

Alternatively, you can download a tarball_.  There haven't been any
releases yet.

.. _tarball: https://github.com/smarnach/pyexiftool/tarball/master

PyExifTool is licenced under GNU GPL version 3 or later.

Example usage::

    import exiftool

    files = ["a.jpg", "b.png", "c.tif"]
    with exiftool.ExifTool() as et:
        metadata = et.get_metadata_batch(files)
    for d in metadata:
        print("{:20.20} {:20.20}".format(d["SourceFile"],
                                         d["EXIF:DateTimeOriginal"]))
"""

from __future__ import unicode_literals

import sys
import subprocess
import os
import json
import warnings
import logging
import codecs
import signal
import threading


try:        # Py3k compatibility
    basestring
except NameError:
    basestring = (bytes, str)

executable = "exiftool"
"""The name of the executable to run.

If the executable is not located in one of the paths listed in the
``PATH`` environment variable, the full path should be given here.
"""

# Sentinel indicating the end of the output of a sequence of commands.
# The standard value should be fine.
sentinel = b"{ready}"

# The block size when reading from exiftool.  The standard value
# should be fine, though other values might give better performance in
# some cases.
block_size = 65536

# constants related to keywords manipulations 
KW_TAGNAME = "IPTC:Keywords"
KW_REPLACE, KW_ADD, KW_REMOVE = range(3)


# This code has been adapted from Lib/os.py in the Python source tree
# (sha1 265e36e277f3)
def _fscodec(encoding=None):
    """Create fsencode() for an encoding, the one of the file system by
    default."""
    if encoding is None:
        encoding = sys.getfilesystemencoding()
    errors = "strict"
    if encoding != "mbcs":
        try:
            codecs.lookup_error("surrogateescape")
        except LookupError:
            pass
        else:
            errors = "surrogateescape"

    def fsencode(filename):
        """
        Encode filename to the filesystem encoding with 'surrogateescape' error
        handler, return bytes unchanged. On Windows, use 'strict' error handler if
        the file system encoding is 'mbcs' (which is the default encoding).
        
        If encoding fails, try UTF-8 as a fallback to handle non-ASCII characters.
        """
        if isinstance(filename, bytes):
            return filename
        else:
            try:
                return filename.encode(encoding, errors)
            except UnicodeEncodeError:
                # Fallback to UTF-8 encoding for non-ASCII characters
                # This handles cases where filesystem encoding can't represent
                # the characters in the filename (issue #379)
                return filename.encode('utf-8', 'surrogateescape')

    return fsencode

fsencode = _fscodec()

def escape_value(value):
    """Escape a value to write it with ExifTool's ``-E`` option.

    The arguments of a command are sent to ExifTool one per line, so a line
    break in a value would start another argument, i.e. ``-XMP:Title=x`` or
    ``-execute``. ``-E`` makes ExifTool decode HTML entities in the values it
    writes, which lets a value keep its line breaks.
    """
    value = str(value).replace('\x00', '')
    for char, entity in (('&', '&amp;'), ('<', '&lt;'), ('>', '&gt;'),
                         ('\n', '&#xA;'), ('\r', '&#xD;')):
        value = value.replace(char, entity)
    return value


def has_line_break(value):
    if isinstance(value, bytes):
        return b'\n' in value or b'\r' in value
    return '\n' in value or '\r' in value


def check_file_name(filename):
    """A file name with a line break would be sent as two arguments, the
    second one could be any option of ExifTool, i.e. -if which runs code.
    """
    if has_line_break(filename):
        raise ValueError('A file name must not contain a line break')


def file_argument(filename):
    """The argument for a file, which ExifTool takes for nothing else.

    ExifTool reads its arguments one per line: a relative name which starts
    with - is an option, one with # is a comment and leading spaces are
    removed.

    :param filename: str or bytes
    :returns: bytes
    :raises ValueError: if it contains a line break
    """
    filename = fsencode(filename)
    if not os.path.isabs(filename):
        # Not abspath(), a/../b is another file if a is a link
        filename = os.path.join(os.getcwdb(), filename)
    check_file_name(filename)
    return filename


def output_argument(filename):
    """The argument for the file ExifTool writes with -o, where %d, %f, ...
    are placeholders."""
    return file_argument(filename).replace(b'%', b'%%')


#string helper
def strip_nl (s):
    return ' '.join(s.splitlines())


# Error checking function
# Note: They are quite fragile, beacsue teh just parse the output text from exiftool
def check_ok (result):
    """Evaluates the output from a exiftool write operation (e.g. `set_tags`)
    
    The argument is the result from the execute method.
    
    The result is True or False.
    """
    return not result is None and (not "due to errors" in result)

def format_error (result):
    """Evaluates the output from a exiftool write operation (e.g. `set_tags`)
    
    The argument is the result from the execute method.
    
    The result is a human readable one-line string.
    """
    if check_ok (result):
        return 'exiftool finished probably properly. ("%s")' % strip_nl(result)
    else:        
        if result is None:
            return "exiftool operation can't be evaluated: No result given"
        else:
            return 'exiftool finished with error: "%s"' % strip_nl(result) 

def _get_prctl():
    """prctl() of the C library on Linux, None elsewhere. It is looked up
    before a process is started: nothing may be imported between fork and
    exec when there are other threads, they could hold a lock.
    """
    if not sys.platform.startswith('linux'):
        return None
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl
    except (ImportError, AttributeError, OSError):
        return None


_prctl = _get_prctl()
_PR_SET_PDEATHSIG = 1


def _exit_with_parent():
    """Run in the exiftool process before it starts, on Linux: it is sent
    SIGINT when elodie exits, also when it is killed (kill -9, out of
    memory). With -stay_open it does not exit at the end of its input, it
    kept running and checked the input 100 times a second. SIGINT lets it
    remove its temporary files like on Ctrl+C.

    Linux sends it when the thread which started the process exits, a
    process for other threads is started by the main thread.
    """
    _prctl(_PR_SET_PDEATHSIG, signal.SIGINT)


class ExifToolError(Exception):
    """ExifTool exited while it ran a command."""


class Singleton(type):
    """Metaclass to use the singleton [anti-]pattern

    A thread can have its own instance, see ExifTool.use_in_thread().
    """
    instance = None
    of_thread = threading.local()

    def __call__(cls, *args, **kwargs):
        own = getattr(cls.of_thread, 'instance', None)
        if own is not None:
            return own
        if cls.instance is None:
            cls.instance = super(Singleton, cls).__call__(*args, **kwargs)
        return cls.instance

class ExifTool(object, metaclass=Singleton):
    """Run the `exiftool` command-line tool and communicate to it.

    You can pass two arguments to the constructor:
    - ``addedargs`` (list of strings): contains additional paramaters for
      the stay-open instance of exiftool
    - ``executable`` (string): file name of the ``exiftool`` executable.
      The default value ``exiftool`` will only work if the executable
      is in your ``PATH``

    Most methods of this class are only available after calling
    :py:meth:`start()`, which will actually launch the subprocess.  To
    avoid leaving the subprocess running, make sure to call
    :py:meth:`terminate()` method when finished using the instance.
    This method will also be implicitly called when the instance is
    garbage collected, but there are circumstance when this won't ever
    happen, so you should not rely on the implicit process
    termination.  Subprocesses won't be automatically terminated if
    the parent process exits, so a leaked subprocess will stay around
    until manually killed.

    A convenient way to make sure that the subprocess is terminated is
    to use the :py:class:`ExifTool` instance as a context manager::

        with ExifTool() as et:
            ...

    .. warning:: Note that there is no error handling.  Nonsensical
       options will be silently ignored by exiftool, so there's not
       much that can be done in that regard.  You should avoid passing
       non-existent files to any of the methods, since this will lead
       to undefied behaviour.

    .. py:attribute:: running

       A Boolean value indicating whether this instance is currently
       associated with a running subprocess.
    """

    def __init__(self, executable_=None, addedargs=None):
        
        if executable_ is None:
            self.executable = executable
        else:
            self.executable = executable_

        if addedargs is None:
            self.addedargs = []
        elif type(addedargs) is list:
            self.addedargs = addedargs
        else:
            raise TypeError("addedargs not a list of strings")
        
        self.running = False
        # Set by abort(), it is not started again
        self.aborted = False

    def another(self):
        """Another instance with the same options, which runs its own
        process. It is not started yet."""
        return type.__call__(type(self), self.executable,
                             list(self.addedargs))

    def use_in_thread(self):
        """Let ExifTool() return this instance in the current thread: an
        instance runs one command at a time."""
        Singleton.of_thread.instance = self

    def start(self):
        """Start an ``exiftool`` process in batch mode for this instance.

        This method will issue a ``UserWarning`` if the subprocess is
        already running.  The process is started with the ``-G`` and
        ``-n`` as common arguments, which are automatically included
        in every command you run with :py:meth:`execute()`.
        """
        if self.running:
            warnings.warn("ExifTool already running; doing nothing.")
            return
        # ExifTool only loads a config file given as the first argument, so
        #  -config is moved there from the common arguments. The path may
        #  be quoted for a shell, the quotes are not part of it.
        addedargs = list(self.addedargs)
        configargs = []
        if '-config' in addedargs:
            index = addedargs.index('-config')
            configargs = ['-config', addedargs[index + 1].strip('"')]
            del addedargs[index:index + 2]
        with open(os.devnull, "w") as devnull:
            procargs = [self.executable] + configargs + [
                "-stay_open", "True",  "-@", "-",
                "-common_args", "-G", "-n"];
            procargs.extend(addedargs)
            logging.debug(procargs) 
            self._process = subprocess.Popen(
                procargs,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=devnull,
                preexec_fn=_exit_with_parent if _prctl else None)
        self.running = True

    def terminate(self):
        """Terminate the ``exiftool`` process of this instance.

        If the subprocess isn't running, this method will do nothing.
        """
        if not self.running:
            return
        try:
            self._process.stdin.write(b"-stay_open\nFalse\n")
            self._process.stdin.flush()
        except OSError:
            # It exited already, i.e. Ctrl+C reached it as well
            pass
        self._stop()

    def abort(self):
        """Stop the process while another thread waits for the result of a
        command, which raises ExifToolError there. It cannot be used
        afterwards, terminate() is still needed.
        """
        self.aborted = True
        try:
            # Not SIGINT, it is ignored while ExifTool starts if elodie runs in
            #  the background of a script
            self._process.terminate()
        except (AttributeError, OSError):
            pass

    def _restart(self):
        if self.aborted:
            raise ExifToolError('ExifTool was stopped')
        self.start()

    def _stop(self):
        """Wait for the exiftool process to exit.

        :returns: int its exit code
        """
        if not self._process.stdin.closed:
            try:
                self._process.communicate()
            except OSError:
                pass
        returncode = self._process.wait()
        del self._process
        self.running = False
        return returncode

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.terminate()

    def __del__(self):
        self.terminate()

    def execute(self, *params):
        """Execute the given batch of parameters with ``exiftool``.

        This method accepts any number of parameters and sends them to
        the attached ``exiftool`` process.  The process must be
        running, otherwise ``ValueError`` is raised.  The final
        ``-execute`` necessary to actually run the batch is appended
        automatically; see the documentation of :py:meth:`start()` for
        the common options.  The ``exiftool`` output is read up to the
        end-of-output sentinel and returned as a raw ``bytes`` object,
        excluding the sentinel.

        The parameters must also be raw ``bytes``, in whatever
        encoding exiftool accepts.  For filenames, this should be the
        system's filesystem encoding.

        .. note:: This is considered a low-level method, and should
           rarely be needed by application developers.
        """
        if not self.running:
            raise ValueError("ExifTool instance not running.")
        # A line break starts another argument, i.e. one of a file name:
        #  -if and other options run code
        for param in params:
            if has_line_break(param):
                raise ValueError(
                    'An argument of ExifTool must not contain a line break')
        command = b"\n".join(params + (b"-execute\n",))
        try:
            self._process.stdin.write(command)
            self._process.stdin.flush()
        except OSError:
            # It exited since the last command (i.e. it was killed), a new
            #  one runs the command which it did not receive
            self._close_pipes()
            self._stop()
            self._restart()
            self._process.stdin.write(command)
            self._process.stdin.flush()
        output = bytearray()
        fd = self._process.stdout.fileno()
        while not output[-32:].strip().endswith(sentinel):
            block = os.read(fd, block_size)
            if not block:
                # It exited while it ran the command (i.e. it crashed on a
                #  file or was killed). A new one is started for the next
                #  commands, the command is not repeated since it may have
                #  been run partly.
                self._close_pipes()
                returncode = self._stop()
                self._restart()
                raise ExifToolError(
                    'ExifTool exited with %s while it ran: %s' % (
                        returncode,
                        b' '.join(params).decode('utf-8', 'replace')[:300]))
            output += block
        return bytes(output.strip()[:-len(sentinel)])

    def _close_pipes(self):
        for pipe in (self._process.stdin, self._process.stdout):
            try:
                pipe.close()
            except OSError:
                pass

    def execute_json(self, *params):
        """Execute the given batch of parameters and parse the JSON output.

        This method is similar to :py:meth:`execute()`.  It
        automatically adds the parameter ``-j`` to request JSON output
        from ``exiftool`` and parses the output.  The return value is
        a list of dictionaries, mapping tag names to the corresponding
        values.  All keys are Unicode strings with the tag names
        including the ExifTool group name in the format <group>:<tag>.
        The values can have multiple types.  All strings occurring as
        values will be Unicode strings.  Each dictionary contains the
        name of the file it corresponds to in the key ``"SourceFile"``.

        The parameters to this function must be either raw strings
        (type ``str`` in Python 2.x, type ``bytes`` in Python 3.x) or
        Unicode strings (type ``unicode`` in Python 2.x, type ``str``
        in Python 3.x).  Unicode strings will be encoded using
        system's filesystem encoding.  This behaviour means you can
        pass in filenames according to the convention of the
        respective Python version – as raw strings in Python 2.x and
        as Unicode strings in Python 3.x.
        """
        params = map(fsencode, params)
        # Some latin bytes won't decode to utf-8.
        # Try utf-8 and fallback to latin.
        # http://stackoverflow.com/a/5552623/1318758
        # https://github.com/jmathai/elodie/issues/127
        output = self.execute(b"-j", *params)
        try:
            return json.loads(output.decode("utf-8"))
        except UnicodeDecodeError:
            return json.loads(output.decode("latin-1"))

    def get_metadata_batch(self, filenames):
        """Return all meta-data for the given files.

        The return value will have the format described in the
        documentation of :py:meth:`execute_json()`.
        """
        return self.execute_json(*[file_argument(f) for f in filenames])

    def get_metadata(self, filename):
        """Return meta-data for a single file.

        The returned dictionary has the format described in the
        documentation of :py:meth:`execute_json()`.
        """
        return self.get_metadata_batch([filename])[0]

    def get_tags_batch(self, tags, filenames):
        """Return only specified tags for the given files.

        The first argument is an iterable of tags.  The tag names may
        include group names, as usual in the format <group>:<tag>.

        The second argument is an iterable of file names.

        The format of the return value is the same as for
        :py:meth:`execute_json()`.
        """
        # Explicitly ruling out strings here because passing in a
        # string would lead to strange and hard-to-find errors
        if isinstance(tags, basestring):
            raise TypeError("The argument 'tags' must be "
                            "an iterable of strings")
        if isinstance(filenames, basestring):
            raise TypeError("The argument 'filenames' must be "
                            "an iterable of strings")
        params = ["-" + t for t in tags]
        params.extend(file_argument(f) for f in filenames)
        return self.execute_json(*params)

    def get_tags(self, tags, filename):
        """Return only specified tags for a single file.

        The returned dictionary has the format described in the
        documentation of :py:meth:`execute_json()`.
        """
        return self.get_tags_batch(tags, [filename])[0]

    def get_tag_batch(self, tag, filenames):
        """Extract a single tag from the given files.

        The first argument is a single tag name, as usual in the
        format <group>:<tag>.

        The second argument is an iterable of file names.

        The return value is a list of tag values or ``None`` for
        non-existent tags, in the same order as ``filenames``.
        """
        data = self.get_tags_batch([tag], filenames)
        result = []
        for d in data:
            d.pop("SourceFile")
            result.append(next(iter(d.values()), None))
        return result

    def get_tag(self, tag, filename):
        """Extract a single tag from a single file.

        The return value is the value of the specified tag, or
        ``None`` if this tag was not found in the file.
        """
        return self.get_tag_batch(tag, [filename])[0]

    def set_tags_batch(self, tags, filenames, output=None):
        """Writes the values of the specified tags for the given files.

        The first argument is a dictionary of tags and values.  The tag names may
        include group names, as usual in the format <group>:<tag>.

        The second argument is an iterable of file names.

        With ``output`` the file (only one) is not changed, the result is
        written to this new file.

        The format of the return value is the same as for
        :py:meth:`execute()`.
        
        It can be passed into `check_ok()` and `format_error()`.
        """
        # Explicitly ruling out strings here because passing in a
        # string would lead to strange and hard-to-find errors
        if isinstance(tags, basestring):
            raise TypeError("The argument 'tags' must be dictionary "
                            "of strings")
        if isinstance(filenames, basestring):
            raise TypeError("The argument 'filenames' must be "
                            "an iterable of strings")
                
        params = [u'-E']
        if any(tag.endswith('RegionInfo') for tag in tags):
            # Structures are written with their own syntax
            params.append(u'-struct')
        for tag, value in tags.items():
            if isinstance(value, (list, tuple)):
                # A list tag: the empty assignment removes the old items, each
                #  further one adds an item
                params.append(u'-%s=' % tag)
                for item in value:
                    params.append(u'-%s=%s' % (tag, escape_value(item)))
            else:
                params.append(u'-%s=%s' % (tag, escape_value(value)))

        # A name which is not valid UTF-8, i.e. of an old disk, is a value as
        #  well (the original name)
        params = [x.encode('utf-8', 'surrogateescape') for x in params]
        if output is not None:
            params.extend([b'-o', output_argument(output)])
        params.extend(file_argument(f) for f in filenames)
        return self.execute(*params)

    def set_tags(self, tags, filename):
        """Writes the values of the specified tags for the given file.

        This is a convenience function derived from `set_tags_batch()`.
        Only difference is that it takes as last arugemnt only one file name
        as a string. 
        """
        return self.set_tags_batch(tags, [filename])
    
    def set_keywords_batch(self, mode, keywords, filenames):
        """Modifies the keywords tag for the given files.

        The first argument is the operation mode:
        KW_REPLACE: Replace (i.e. set) the full keywords tag with `keywords`.
        KW_ADD:     Add `keywords` to the keywords tag. 
                    If a keyword is present, just keep it.
        KW_REMOVE:  Remove `keywords` from the keywords tag. 
                    If a keyword wasn't present, just leave it.

        The second argument is an iterable of key words.    

        The third argument is an iterable of file names.

        The format of the return value is the same as for
        :py:meth:`execute()`.
        
        It can be passed into `check_ok()` and `format_error()`.
        """
        # Explicitly ruling out strings here because passing in a
        # string would lead to strange and hard-to-find errors
        if isinstance(keywords, basestring):
            raise TypeError("The argument 'keywords' must be "
                            "an iterable of strings")
        if isinstance(filenames, basestring):
            raise TypeError("The argument 'filenames' must be "
                            "an iterable of strings")
                
        params = [u'-E']

        kw_operation = {KW_REPLACE:"-%s=%s",
                        KW_ADD:"-%s+=%s",
                        KW_REMOVE:"-%s-=%s"}[mode]

        kw_params = [kw_operation % (KW_TAGNAME, escape_value(w))
                     for w in keywords]

        params.extend(kw_params)
        params = [fsencode(x) for x in params]
        params.extend(file_argument(f) for f in filenames)
        logging.debug (params)
        return self.execute(*params)
    
    def set_keywords(self, mode, keywords, filename):
        """Modifies the keywords tag for the given file.

        This is a convenience function derived from `set_keywords_batch()`.
        Only difference is that it takes as last argument only one file name
        as a string. 
        """
        return self.set_keywords_batch(mode, keywords, [filename])
