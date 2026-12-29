"""Brain-side apps. Importing this package registers the built-in ones in
launcher order."""

from . import chat, notes, pomodoro, echo, settings  # noqa: F401  (import for side effect: registration)
from .base import App, AppContext, Event, MicFrame, app_class, register, registered_apps
from .launcher import LauncherApp

__all__ = ["App", "AppContext", "Event", "MicFrame", "LauncherApp", "app_class", "register",
           "registered_apps"]
