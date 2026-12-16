"""Prepare the per-wallet config directories before the session starts."""

import os
from pathlib import Path
import pwd
import sys
import tempfile


def repair_directory(parent, name, user, children):
    """Repair only known directory inodes from older sessions, never their contents."""
    try:
        fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except FileNotFoundError:
        return  # Missing paths are created as the desktop user below.
    try:
        if os.fstat(fd).st_uid == 0:
            os.fchown(fd, user.pw_uid, user.pw_gid)
        for child, descendants in children.items():
            repair_directory(fd, child, user, descendants)
    finally:
        os.close(fd)


def publish(path, content):
    # Concurrent sessions share the home. Readers must see a complete file.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(content)
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o644)
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def main(wallpaper):
    user = pwd.getpwnam("aXonian")
    config = Path(user.pw_dir) / ".config"
    # In particular, leave the root-owned axonos/ssh subtree alone.
    directories = {"axonos": {}}
    if wallpaper:
        directories["xfce4"] = {
            "xfconf": {"xfce-perchannel-xml": {}},
            "panel": {"launcher-7": {}, "launcher-9": {}},
            "xfwm4": {},
        }
    repair_directory(None, config, user, directories)

    os.setgroups([])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    template = config / "axonos" / "selected_template"
    template.parent.mkdir(parents=True, exist_ok=True)
    selected = os.getenv("AXONOS_SELECTED_TEMPLATE")
    if selected:
        publish(template, (selected + "\n").encode())
    else:
        template.unlink(missing_ok=True)

    if wallpaper:
        xfce = config / "xfce4"
        (xfce / "panel").mkdir(parents=True, exist_ok=True)
        channels = xfce / "xfconf" / "xfce-perchannel-xml"
        channels.mkdir(parents=True, exist_ok=True)
        if Path(wallpaper).is_file():
            publish(channels / "xfce4-desktop.xml", Path(wallpaper).read_bytes())


if __name__ == "__main__":
    main(sys.argv[1])
