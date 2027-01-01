"""A desktop notification when archiving needs somebody, or is finished.

The archiver is detached and silent: without this, "done", "blocked" and "three
pages could not be archived" are lines in a log nobody is reading.

Windows only, through Windows PowerShell and the WinRT toast API, so there is no
dependency: Windows-Toasts brings the winrt bindings for one call, and winotify,
which does what this does, looked unmaintained when checked (2027-01). Other
systems get the log line. Nothing leaves the machine.
"""

import base64
import logging
import os
import subprocess
import sys

log = logging.getLogger("archive_notify")

#: Windows shows a toast only for a registered application id; this is Windows
#: PowerShell's own.
_APP_ID = (
    "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"
)

#: The text arrives in environment variables, never in the script, so a title
#: taken from a file name cannot be read as PowerShell.
_SCRIPT = """
$ErrorActionPreference = 'Stop'
$type = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$xml = $type::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$text = $xml.GetElementsByTagName('text')
$null = $text.Item(0).AppendChild($xml.CreateTextNode($env:CI_TOAST_TITLE))
$null = $text.Item(1).AppendChild($xml.CreateTextNode($env:CI_TOAST_BODY))
$toast = [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime]::new($xml)
$type::CreateToastNotifier($env:CI_TOAST_APP).Show($toast)
"""


def _show(title, body):
    """Put one toast on screen. True when Windows accepted it."""
    if sys.platform != "win32":
        return False
    encoded = base64.b64encode(_SCRIPT.encode("utf-16-le")).decode("ascii")
    env = dict(
        os.environ,
        CI_TOAST_TITLE=title,
        CI_TOAST_BODY=body,
        CI_TOAST_APP=_APP_ID,
    )
    try:
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive"]
            + ["-EncodedCommand", encoded],
            env=env,
            capture_output=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("Could not show a notification: %s", exc)
        return False
    if done.returncode:
        log.debug("Could not show a notification: %s", done.stderr[-500:])
    return done.returncode == 0


def send(title, body, *, enabled=True):
    """Log ``title`` and ``body``, and show them unless ``enabled`` is false
    (``pipeline.archive_notify``)."""
    log.info("%s: %s", title, body)
    if enabled:
        _show(title, body)
