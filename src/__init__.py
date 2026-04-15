from calibre.customize import InterfaceActionBase


class MinimalFlaskPlugin(InterfaceActionBase):
    name = "Calibre KOReader Sync Server"
    description = "KOReader sync server embedded in calibre."
    supported_platforms = ["windows", "osx", "linux"]
    author = "Exhen"
    version = (0, 1, 0)
    minimum_calibre_version = (6, 0, 0)

    actual_plugin = "calibre_plugins.min_flask_ia.ui:MinimalFlaskInterfaceAction"

    def is_customizable(self):
        return True

    def config_widget(self):
        from calibre_plugins.min_flask_ia.config import ConfigWidget

        gui = getattr(self.actual_plugin_, "gui", None)
        return ConfigWidget(gui=gui)

    def save_settings(self, config_widget):
        config_widget.save_settings()
        ac = self.actual_plugin_
        if ac is not None:
            ac.apply_settings()
