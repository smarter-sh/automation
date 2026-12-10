#!/usr/bin/env python3
"""Tell whether a request's path is an obvious intrusion probe, and of which kind.

Smarter is a Django application. No visitor, browser or api client of it ever asks for ``/.env``,
``/wp-login.php``, ``/+CSCOE+/logon.html`` or ``/cgi-bin/``: only a scanner looking for a weakness
does. Each :class:`Category` is one family of such requests, matched by a regular expression on the
request's decoded, lower-cased path (or, for traversal and injection, its path and query string).

The patterns are deliberately narrow: a request that matches is a probe, beyond doubt. A request
that matches nothing is not reported, even if it was odd. ``/.well-known/`` is a real standard, and
never a probe.

It uses only Python's standard library:

- ``re`` is regular expressions: each category's pattern.
- ``posixpath.normpath`` resolves ``..`` and ``.`` in a path, as the platform's sensitive files
  middleware does.
- ``urllib.parse`` splits a request target into its path and query string, and decodes ``%xx``.
"""

import posixpath
import re
import urllib.parse
from dataclasses import dataclass

REPEATED_SLASHES = re.compile(r"/+")
"""Collapses repeated slashes in a path."""


@dataclass(frozen=True)
class Category:
    """One family of probes."""

    name: str
    """A short name, e.g. ``secrets``: safe for the run's public summary."""

    description: str
    """What the probe looks for, for people."""

    pattern: re.Pattern
    """What a probe of this family looks like."""

    whole_target: bool = False
    """Whether the pattern is matched against the path and the query string, not the path alone."""


CATEGORIES = (
    Category(
        name="traversal",
        description="path traversal, or a system file",
        pattern=re.compile(r"\.\./|/etc/(passwd|shadow|hosts)|win\.ini|boot\.ini|/proc/self/"),
        whole_target=True,
    ),
    Category(
        name="injection",
        description="code, command or SQL injection",
        pattern=re.compile(
            r"\$\{jndi:|<script|union(\s|\+|/\*\*/)+select|\bor\s+1=1|;\s*(wget|curl)\s|"
            r"eval\(|base64_decode\(|/bin/(ba)?sh"
        ),
        whole_target=True,
    ),
    Category(
        name="secrets",
        description="a secret, a key, or a hidden file such as .env or .git",
        pattern=re.compile(
            r"(^|/)\.(?!well-known(/|$))[^/]+|id_[rd]sa|(^|/)credentials(\.\w+)?$|"
            r"secrets?\.(json|ya?ml|txt)$|\.(pem|p12|pfx|jks|keystore)$"
        ),
    ),
    Category(
        name="php",
        description="PHP, WordPress or a PHP framework",
        pattern=re.compile(
            r"\.php\d?(/|$)|(^|/)wp-(admin|content|includes|json|login|config)|xmlrpc|phpmyadmin|(^|/)pma(/|$)|"
            r"(^|/)(livewire|sanctum|telescope|_ignition|vendor/phpunit)(/|$)"
        ),
    ),
    Category(
        name="vpn-login",
        description="a VPN, firewall or mail appliance's login page",
        pattern=re.compile(
            r"global-protect|\+cscoe\+|dana-na|logonpoint|(^|/)sslvpn|(^|/)remote/login|(^|/)vpn/|"
            r"(^|/)userportal/|(^|/)owa(/|$)|(^|/)ecp/|autodiscover|(^|/)hnap1|(^|/)boaform"
        ),
    ),
    Category(
        name="other-stack",
        description="another platform's scripts or admin pages",
        pattern=re.compile(
            r"\.(jsp|jspx|asp|aspx|ashx|cgi|esp|action)(/|$)|(^|/)cgi-bin/|(^|/)actuator(/|$)|(^|/)solr/|"
            r"(^|/)jenkins|(^|/)manager/html|(^|/)server-status"
        ),
    ),
    Category(
        name="backup",
        description="a backup, an archive or a database dump",
        pattern=re.compile(
            r"\.(bak|old|orig|save|swp|sql|sql\.gz|tar|tar\.gz|tgz|zip|rar|7z)$|~$|(^|/)(backup|dump)s?(/|$|\.)"
        ),
    ),
)
"""Every family of probes, in the order they are tried: the first that matches names the probe."""


def decode(text: str) -> str:
    """
    Decode a url's ``%xx`` escapes twice, as a scanner often encodes them twice to slip past a filter.

    :param text: e.g. ``/%252e%252e/etc/passwd``.
    :returns: e.g. ``/../etc/passwd``.
    """
    once = urllib.parse.unquote(text)
    return urllib.parse.unquote(once)


def normalize_path(path: str) -> str:
    """
    Normalize a request's path the way the platform's sensitive files middleware does.

    :param path: The raw path, e.g. ``/%2BCSCOE%2B//logon.html``.
    :returns: The decoded, lower-cased path, without repeated slashes or ``..``, e.g. ``/+cscoe+/logon.html``.
    """
    decoded = decode(path)
    backslashes_replaced = decoded.replace("\\", "/")
    collapsed = REPEATED_SLASHES.sub("/", backslashes_replaced)
    resolved = posixpath.normpath(collapsed)
    if not resolved.startswith("/"):
        resolved = "/" + resolved
    return resolved.lower()


def classify(target: str) -> Category | None:
    """
    Tell which family of probes a request belongs to, if any.

    :param target: The request's target, as the access log shows it: its path and query string,
        e.g. ``/wp-login.php?redirect_to=x``.
    :returns: The first category that matches, or None if the request is not an obvious probe.
    """
    parts = urllib.parse.urlsplit(target)
    raw_path = decode(parts.path)
    lower_raw_path = raw_path.lower()
    path = normalize_path(parts.path)
    query = decode(parts.query)
    whole_target = f"{lower_raw_path}?{query.lower()}"
    for category in CATEGORIES:
        text = whole_target if category.whole_target else path
        if category.pattern.search(text):
            return category
    return None


def describe(name: str) -> str:
    """
    Describe a category by its name.

    :param name: e.g. ``secrets``.
    :returns: Its description, or the name itself if no category has it.
    """
    for category in CATEGORIES:
        if category.name == name:
            return category.description
    return name
