"""Disclosure rules shared by saved text, image metadata and opaque positions."""

import re
from urllib.parse import unquote

from .security import redact

_PRIVATE = re.compile(r"""(?ix)
    \b(?:raw[_-]?reasoning|private[_-]?reasoning|encrypted[_-]?content|
    reasoning[_-]?content|chain[_-]?of[_-]?thought)\b
    | ['"](?:type['"]\s*:\s*['"]reasoning|reasoning['"]\s*:)
    | <(?:analysis|think|reasoning)> | -----BEGIN\s+[\w ]*PRIVATE\s+KEY-----
""")
_CREDENTIAL = re.compile(r"""(?ix)
    (?<![a-z0-9])(?:
        (?:set-)?cookie['"]?\s*[:=][^\r\n]*
        | (?:authorization|(?:api|access|private)[_-]?key|(?:id|access|refresh|auth)[_-]?token|
             password|token|secret|client[_-]?secret|session[_-]?id)['"]?\s*[:=]\s*
          (?:"[^"\n]*"|'[^'\n]*'|(?:basic|bearer)\s+[^\s,;]+|[^\s,;]+)
        | (?:github_pat_|gh[pousr]_|xox[baprs]-)[\w-]{10,}
    )
""")
_URI_CREDENTIAL = re.compile(r"""(?ix)
    \b[a-z][a-z0-9+.-]{1,31}://[^\s'"<>/?\#@]*@
    | (?<!\S)//[a-z0-9._~%-]+:[^\s'"<>/?\#@]+@
    | [?&](?:\w*token|api[_-]?key|key|auth|signature|sig|password|x-amz-[\w-]+)=
""")
_ABSOLUTE = re.compile(r"(?i)^(?:file://|[a-z]:[\\/]|[\\/]|~[\\/])")
_PATH_FIELD = {"path", "cwd", "renamedTo", "move_path"}
# Respect matching quotes around paths with spaces. Lone separators and
# single-backslash escapes are common source literals. Require a path
# component after a slash, or a drive or UNC host for Windows paths.
_LOCATION = re.compile(r"""(?ix)
    \b[a-z][\w+.-]{0,31}://[^\s'"`<>]+
    | (?P<quote>['"`])(?P<path>[ \t]*
        (?:file://|[a-z]:[\\/]|~[\\/]|\.\.[\\/]|/(?=[^\s/'"`])|(?:\\\\|//)(?=[\w.-]+[\\/]))
        [^\r\n]*?)(?P=quote)
    | (?<![\w:/\.])(?:[a-z]:[\\/]|\\\\(?=[\w.-]+[\\/])|/(?!/)(?=[^\s'"`/<>]+/)|~[\\/]|\.\.[\\/])[^\s'"`<>]+
""")


def hidden(record):
    if (any(record.get(k) for k in ("hidden", "private", "isHidden", "isPrivate"))
            or record.get("visibility") in ("hidden", "private", "internal")
            or record.get("phase") not in (None, "commentary", "partial_answer", "final_answer")):
        return True
    moderation = record.get("moderation")
    if moderation is None:
        return False
    if not isinstance(moderation, dict):
        return True
    display = moderation.get("display")
    if display is None:
        return moderation.get("moderated") is not False
    return not isinstance(display, dict) or display.get("mode") != "show"


def sensitive(value):
    return bool(_PRIVATE.search(value) or _CREDENTIAL.search(value) or _URI_CREDENTIAL.search(value)
                or redact(value) != value)


def safe_position(value, limit):
    """Signed positions are authentic but readable. Check before encoding."""
    if (not isinstance(value, str) or not 0 < len(value) <= limit
            or not value.isprintable() or not value.strip() or value in (".", "..")):
        return False
    text = unquote(value) if "%" in value else value
    return (not sensitive(value) and (text == value or not sensitive(text))
            and not _ABSOLUTE.match(text.strip()) and not re.search(
                r"(?i)(?:file://|(?:^|[\s'\"])(?:/|[a-z]:[\\/])|(?:^|[\\/])\.\.([\\/]|$))", text))


def _path(text, project):
    # Display only. Never consult a filesystem path or fetch a URI.
    if ".." in text.replace("\\", "/").split("/"):
        return "[PATH]"
    path = text.strip()
    if path == "/dev/null" or not _ABSOLUTE.match(path):
        return text
    if project and (path == project or path.startswith((project + "/", project + "\\"))):
        return text
    return "[PATH]"


def clean(value, project=None, field=None):
    if _PRIVATE.search(value):
        return "[REDACTED]"

    def location(match):
        text = match[0]
        if match["quote"]:
            return match["quote"] + _path(match["path"], project) + match["quote"]
        if "://" in text and not text.lower().startswith("file://"):
            return "[REDACTED]" if _URI_CREDENTIAL.search(unquote(text)) else text
        return _path(text, project)

    if field in _PATH_FIELD:
        value = _path(value, project)
    elif field == "url" and not value.lower().startswith(("http://", "https://")):
        return "[REDACTED]"
    else:
        value = _LOCATION.sub(location, value)
    if _URI_CREDENTIAL.search(value):
        return "[REDACTED]"
    return redact(_CREDENTIAL.sub("[REDACTED]", value))
