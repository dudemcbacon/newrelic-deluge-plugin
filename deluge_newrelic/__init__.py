#
# Copyright (C) 2026 Brandon Burnett
#
# Licensed under GNU General Public License 3.0, or later, to match Deluge,
# whose internals this plugin imports.
#

from deluge.plugins.init import PluginInitBase


class CorePlugin(PluginInitBase):
    def __init__(self, plugin_name):
        from .core import Core as _pluginCls

        self._plugin_cls = _pluginCls
        super().__init__(plugin_name)
