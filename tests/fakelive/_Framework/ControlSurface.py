"""Fake of Live's _Framework.ControlSurface: records what the script logs and shows."""

import Live


class ControlSurface(object):

    def __init__(self, c_instance):
        self.c_instance = c_instance
        self.logged = []
        self.shown = []

    def song(self):
        return Live.Application.get_application().get_document()

    def log_message(self, *parts):
        self.logged.append(" ".join(str(p) for p in parts))

    def show_message(self, text):
        self.shown.append(text)

    def update_display(self):
        pass

    def disconnect(self):
        pass
