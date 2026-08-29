#
# Copyright (C) 2026 Brandon Burnett
#
# Licensed under GNU General Public License 3.0, or later, to match Deluge,
# whose internals this plugin imports.
#

from setuptools import find_packages, setup

__plugin_name__ = 'NewRelic'
__author__ = 'Brandon Burnett'
__version__ = '0.1'
__license__ = 'GPLv3'
__description__ = 'Report Deluge session metrics and torrent events to New Relic'

setup(
    name=__plugin_name__,
    version=__version__,
    description=__description__,
    author=__author__,
    license=__license__,
    long_description=__description__,
    packages=find_packages(),
    # Core-only plugin: it has no preferences pane, so there is no
    # deluge.plugin.gtk3ui or deluge.plugin.web entry point. It still appears
    # in the WebUI plugin list, which is populated from the daemon.
    entry_points="""
    [deluge.plugin.core]
    %s = deluge_%s:CorePlugin
    """
    % (__plugin_name__, __plugin_name__.lower()),
)
