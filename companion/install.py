"""Put the Remote Script where Live finds it: <User Library>\\Remote Scripts\\AbleShare, and take it away again.

The exe carries its own copy of the script and installs it on every start when it's missing or another version.
A link (the developer setup: a junction to the repo) is never touched.
"""

import glob
import os
import re
import shutil
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the repo, or the exe's unpacked files
SOURCE = os.path.join(ROOT, "remote_script", "AbleShare")
VERSION_RE = re.compile(r'^VERSION = "([^"]+)"', re.M)


def user_libraries():
    """Every User Library Live 12 is set to use (Settings -> Library), else the default one."""
    found = []
    for cfg in glob.glob(os.path.join(os.environ.get("APPDATA", ""), "Ableton", "Live 12*", "Preferences", "Library.cfg")):
        try:
            project = ET.parse(cfg).find("./ContentLibrary/UserLibrary/LibraryProject")
            path = os.path.join(project.find("ProjectPath").get("Value"), project.find("ProjectName").get("Value"))
        except (ET.ParseError, OSError, AttributeError, TypeError):
            continue
        path = os.path.normpath(path)
        if path not in found:
            found.append(path)
    return found or [os.path.join(os.path.expanduser("~"), "Documents", "Ableton", "User Library")]


def script_version(folder):
    try:
        with open(os.path.join(folder, "surface.py"), encoding="utf-8") as f:
            match = VERSION_RE.search(f.read())
        return match.group(1) if match else None
    except OSError:
        return None


def install(libraries=None, source=SOURCE):
    """Install or update the script in each User Library. Returns messages for the user."""
    wanted = script_version(source)
    messages = []
    for library in libraries or user_libraries():
        target = os.path.join(library, "Remote Scripts", "AbleShare")
        if os.path.islink(target) or getattr(os.path, "isjunction", lambda p: False)(target):
            continue  # a developer's link to the repo
        have = script_version(target)
        if have == wanted:
            continue
        try:
            if os.path.isdir(target):
                shutil.rmtree(target)
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        except OSError as e:
            messages.append("Could not install the AbleShare Remote Script in %s: %s" % (target, e))
            continue
        messages.append("%s the AbleShare Remote Script %s in %s.\nRestart Live, then pick AbleShare under Settings > "
                        "Link, Tempo & MIDI > Control Surface (Input and Output: None)."
                        % ("Updated" if have else "Installed", wanted, target))
    return messages


def uninstall(data_dir, libraries=None):
    """Remove the Remote Script from each User Library and AbleShare's own settings, keys and logs (data_dir).
    Samples friends sent (Documents\\AbleShare\\Samples) are kept: sets may use them. Returns what couldn't go."""
    problems = []
    targets = [os.path.join(library, "Remote Scripts", "AbleShare") for library in libraries or user_libraries()]
    for target in targets + [data_dir]:
        if os.path.islink(target) or getattr(os.path, "isjunction", lambda p: False)(target):
            continue  # a developer's link to the repo: removing it would reach into the repo
        if os.path.isdir(target):
            try:
                shutil.rmtree(target)
            except OSError as e:
                problems.append("Could not remove %s: %s" % (target, e))
    return problems
