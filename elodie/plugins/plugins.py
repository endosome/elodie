"""
Plugin object.

.. moduleauthor:: Jaisen Mathai <jaisen@jmathai.com>
"""

import io
import os

from json import dumps, loads
from importlib import import_module

from elodie import constants
from os.path import dirname, dirname, isdir, isfile
from os import mkdir
from sys import exc_info
from traceback import format_exc

from elodie.compatability import _bytes
from elodie.config import load_config_for_plugin, load_plugin_config
from elodie.constants import application_directory
from elodie import constants
from elodie import log


class ElodiePluginError(Exception):
    """Exception which can be thrown by plugins to return failures.
    """
    pass


class PluginBase(object):
    """Base class which all plugins should inherit from.
       Defines stubs for all methods and exposes logging and database functionality
    """
    __name__ = 'PluginBase'

    def __init__(self):
        # Loads the config for the plugin from config.ini
        self.config_for_plugin = load_config_for_plugin(self.__name__)
        self.db = PluginDb(self.__name__)

    def after(self, file_path, destination_folder, final_file_path, metadata):
        pass

    def after_update(self, file_path, destination_folder, final_file_path,
                     metadata):
        """Called for a file of the library which was updated, and moved from
        file_path to final_file_path if its name or folder changed. Plugins
        which do not tell it from an import only have after()."""
        self.after(file_path, destination_folder, final_file_path, metadata)

    def batch(self):
        pass

    def before(self, file_path, destination_folder):
        pass

    def log(self, msg):
        # Writes an info log not shown unless being run in --debug mode.
        log.info(dumps(
            {self.__name__: msg}
        ))

    def display(self, msg):
        # Writes a log for all modes and will be displayed.
        log.all(dumps(
            {self.__name__: msg}
        ))

class PluginDb(object):
    """A database module which provides a simple key/value database.
       The database is a JSON file located at %application_directory%/plugins/%pluginname.lower()%.json
    """
    def __init__(self, plugin_name):
        self.plugin_name = plugin_name
        self.db_file = '{}/plugins/{}.json'.format(
            application_directory(),
            plugin_name.lower()
        )

        # If the plugin db directory does not exist, create it
        if(not isdir(dirname(self.db_file))):
            mkdir(dirname(self.db_file))

        # If the db file does not exist we initialize it
        if(not isfile(self.db_file)):
            with io.open(self.db_file, 'wb') as f:
                f.write(_bytes(dumps({})))


    def get(self, key):
        with io.open(self.db_file, 'r') as f:
            db = loads(f.read())

        if(key not in db):
            return None

        return db[key]

    def set(self, key, value):
        if constants.dry_run:
            print(f"[DRY-RUN][{self.plugin_name}] Would save to database '{key}': {value}")
            return
        
        with io.open(self.db_file, 'r') as f:
            data = f.read()
            db = loads(data)

        db[key] = value
        self._write(db)

    def get_all(self):
        with io.open(self.db_file, 'r') as f:
            db = loads(f.read())
        return db

    def delete(self, key):
        if constants.dry_run:
            print(f"[DRY-RUN][{self.plugin_name}] Would delete from plugin database: {key}")
            return
            
        with io.open(self.db_file, 'r') as f:
            db = loads(f.read())

        # delete key without throwing an exception
        db.pop(key, None)
        self._write(db)

    def _write(self, db):
        # Written to another file which then replaces the database, so a
        #  write which is interrupted (i.e. Ctrl-C) does not corrupt it.
        new_content = dumps(db, ensure_ascii=False).encode('utf8')
        temporary_file = self.db_file + '.tmp'
        try:
            with io.open(temporary_file, 'wb') as f:
                f.write(new_content)
            os.replace(temporary_file, self.db_file)
        except BaseException:
            if os.path.exists(temporary_file):
                os.remove(temporary_file)
            raise


class Plugins(object):
    """Plugin object which manages all interaction with plugins.
       Exposes methods to load plugins and execute their methods.
    """

    def __init__(self):
        self.plugins = []
        self.classes = {}
        self.loaded = False

    def load(self):
        """Load plugins from config file.
        """
        # If plugins have been loaded then return
        if self.loaded == True:
            return

        plugin_list = load_plugin_config()
        for plugin in plugin_list:
            plugin_lower = plugin.lower()
            try:
                # We attempt to do the following.
                #  1. Load the module of the plugin.
                #  2. Instantiate an object of the plugin's class.
                #  3. Add the plugin to the list of plugins.
                #  
                #  #3 should only happen if #2 doesn't throw an error
                this_module = import_module('elodie.plugins.{}.{}'.format(plugin_lower, plugin_lower))
                self.classes[plugin] = getattr(this_module, plugin)()
                # We only append to self.plugins if we're able to load the class
                self.plugins.append(plugin)
            except Exception as e:
                log.error('Could not load plugin {}: {}'.format(plugin, e))
                log.info(format_exc())

        self.loaded = True

    def run_all_after(self, file_path, destination_folder, final_file_path, metadata, updated=False):
        """Process `after` methods of each plugin that was loaded.

        :param bool updated: The file was in the library already,
            `after_update` is called.
        """
        method = 'after_update' if updated else 'after'
        self.load()
        pass_status = True
        for cls in self.classes:
            this_method = getattr(self.classes[cls], method)
            # We try to call the plugin's `after()` method.
            # If the method explicitly raises an ElodiePluginError we'll fail the import
            #  by setting pass_status to False.
            # If any other error occurs we log the message and proceed as usual.
            # By default, plugins don't change behavior.
            try:
                this_method(file_path, destination_folder, final_file_path, metadata)
                log.info('Called {}() for {}'.format(method, cls))
            except ElodiePluginError as err:
                log.warn('Plugin {} raised an exception in run_all_after: {}'.format(cls, err))
                log.info(format_exc())
                pass_status = False
            except Exception as e:
                log.error('Plugin {} failed in {}(): {}'.format(cls, method, e))
                log.info(format_exc())
        return pass_status

    def run_batch(self):
        self.load()
        pass_status = True
        for cls in self.classes:
            this_method = getattr(self.classes[cls], 'batch')
            # We try to call the plugin's `before()` method.
            # If the method explicitly raises an ElodiePluginError we'll fail the import
            #  by setting pass_status to False.
            # If any other error occurs we log the message and proceed as usual.
            # By default, plugins don't change behavior.
            try:
                result = this_method()
                log.info('Called batch() for {}'.format(cls))
                # Plugins return a tuple of whether it succeeded and a count
                if isinstance(result, tuple) and result and result[0] is False:
                    pass_status = False
            except ElodiePluginError as err:
                log.warn('Plugin {} raised an exception in run_batch: {}'.format(cls, err))
                log.info(format_exc())
                pass_status = False
            except Exception as e:
                log.error('Plugin {} failed in batch(): {}'.format(cls, e))
                log.info(format_exc())
        return pass_status

    def run_all_before(self, file_path, destination_folder):
        """Process `before` methods of each plugin that was loaded.
        """
        self.load()
        pass_status = True
        for cls in self.classes:
            this_method = getattr(self.classes[cls], 'before')
            # We try to call the plugin's `before()` method.
            # If the method explicitly raises an ElodiePluginError we'll fail the import
            #  by setting pass_status to False.
            # If any other error occurs we log the message and proceed as usual.
            # By default, plugins don't change behavior.
            try:
                this_method(file_path, destination_folder)
                log.info('Called before() for {}'.format(cls))
            except ElodiePluginError as err:
                log.warn('Plugin {} raised an exception in run_all_before: {}'.format(cls, err))
                log.info(format_exc())
                pass_status = False
            except Exception as e:
                log.error('Plugin {} failed in before(): {}'.format(cls, e))
                log.info(format_exc())
        return pass_status
