#!/usr/bin/env python3
"""Redact credentials and personal data from downloaded logs, in place, before anyone reviews them.

Usage::

    python3 -E -s scripts/pod_log/redact.py <folder>

Every ``*.log`` and ``*.txt`` file under the folder is rewritten, with each match replaced by a
placeholder that names what it was, e.g. ``<redacted:email>``, so that a reviewer still sees
that, e.g., a log line carries an email address. It prints only counts, never what it found.

It runs before an automated review (``.github/workflows/podLogReview.yml``) writes public GitHub
issues from the logs: the issues must never quote a credential or a person's data. The patterns
follow the built-in detectors of the platform's Guardrail, in smarter-sh/smarter
(``smarter.apps.guardrail.services.strategies.detectors``), and this script copies them rather than
importing them, so that it runs without Django.

Smarter's logs must never hold a credential or personal data, so redacting is a safety net, not
the fix: **every redaction is a finding.** Either Smarter logged something it must not, and the
code that wrote the line must change, or a pattern here matched something harmless, and the
pattern must change. Both get a GitHub issue. So the script also writes :data:`REPORT_NAME` in the
folder, which says where each placeholder is (file, kind, line numbers, never the value), the
review's prompt names the count, a run with redactions is never reported as healthy, and the
workflow's log gets a warning.

The one exception is kubectl's own output, in ``inventory/``: it prints the AWS account id in every
ECR image name and in the IRSA role's ARN, so every run redacts it there. Those placeholders are
still written, so the id never reaches an issue, but :data:`EXPECTED` keeps them out of the report's
``total``, which counts findings only. Otherwise no review could ever be healthy
(smarter-sh/smarter#1002).

It uses only Python's standard library, which comes with every Python install:

- ``argparse`` reads the command line: here, the one argument, the folder.
- ``pathlib`` handles file paths as objects: ``Path.rglob("*")`` lists every file under a folder,
  at any depth, and ``read_text()`` and ``write_text()`` read and replace a whole file.
- ``re`` is regular expressions: :data:`PATTERNS` describes what a credential looks like, and
  ``Pattern.sub()`` replaces every match in a text with what a function returns for it.
- ``ipaddress`` parses an IP address and says whether it is private (``10.0.0.1``) or public.
- ``json`` writes the report, :data:`REPORT_NAME`, and reads it back in :func:`read_report`.
- ``collections.Counter`` is a dict that counts: ``counts["email"] += 1`` works even before the
  first email, starting from 0.
- ``functools.partial`` fills in some of a function's arguments ahead of time, so that
  ``Pattern.sub()``, which passes only the match, can call :func:`redact_match` with its kind and
  counts too.
- ``sys`` gives the exit code and the error stream (``sys.stderr``).
"""

import argparse
import collections
import functools
import ipaddress
import json
import pathlib
import re
import sys

DESCRIPTION = "Redact credentials and personal data from downloaded logs, in place."
"""The command line's description."""

NOT_A_CALL = r"(?!(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*\()"
"""A lookahead that fails on a Python call, e.g. ``self.authenticate_credentials(auth[1])``.

Python prints each frame's source line in a traceback, so ``user, auth_token = super().authenticate(token)``
is source code, not a value: the "token" and "secret" patterns skip it.
"""

PATTERNS: list[tuple[str, re.Pattern]] = [
    # In this order: a credential is redacted whole before the "token" and "secret" patterns below,
    # which would redact only part of it. The examples are shortened with "…".
    #
    # A PEM private key: the whole block, from its "-----BEGIN <type> PRIVATE KEY-----" line,
    # e.g. RSA or EC, through its base64 lines to the matching END line, or to the end of a log
    # that was cut off inside it.
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")),
    #
    # A JSON Web Token: three base64url parts, the first two starting with eyJ ('{"' encoded):
    #   eyJhbGciOi….eyJzdWIiOi….SflKxwRJSM…
    ("jwt", re.compile(r"(?<![\w-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![\w-])")),
    #
    # A provider's api key, recognized by its prefix. Not part of a longer word.
    (
        "api-key",
        re.compile(
            r"""(?<![\w-])(?:
                sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}       # OpenAI or Anthropic: sk-proj-Ab3…, sk-ant-api03-…
              | gh[pousr]_[A-Za-z0-9]{36,}                 # GitHub token: ghp_16C7e42F…
              | github_pat_[A-Za-z0-9_]{22,}               # GitHub fine-grained token: github_pat_11ABC…
              | xox[abposr]-[A-Za-z0-9-]{10,}              # Slack token: xoxb-1234-5678-AbCd…
              | AIza[0-9A-Za-z_-]{35}                      # Google api key: AIzaSyD…
              | (?:sk|rk)_(?:live|test)_[0-9A-Za-z]{24,}   # Stripe secret or restricted key: sk_live_51H…
              | glpat-[A-Za-z0-9_-]{20,}                   # GitLab token: glpat-xYz…
              | hf_[A-Za-z0-9]{30,}                        # Hugging Face token: hf_AbCd…
            )(?![\w-])""",
            re.VERBOSE,
        ),
    ),
    #
    # An AWS access key id: AKIA (long-lived) or ASIA (temporary), then 16 capital letters or
    # digits, 20 characters in all.
    ("aws-access-key", re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}(?![A-Z0-9])")),
    #
    # The 12-digit account id in an AWS ARN, arn:aws:<service>:<region>:<account id>:<resource>;
    # the rest of the ARN stays.
    ("aws-account-id", re.compile(r"arn:aws:[\w-]+:[\w-]*:(?P<value>\d{12}):")),
    #
    # The same account id as the first label of an ECR registry's hostname, in every image name
    # of kubectl's output, e.g. describe.txt's Image: lines and images.txt; the rest stays:
    #   123456789012.dkr.ecr.us-east-2.amazonaws.com/smarter:v1 -> <redacted:aws-account-id>.dkr.ecr.…
    ("aws-account-id", re.compile(r"(?<![\w.-])(?P<value>\d{12})(?=\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com)")),
    #
    # The user and password in a url; the host stays:
    #   mysql://smarter:s3cret@db:3306/ -> mysql://<redacted:password-in-url>@db:3306/
    # A password that starts with "*" is already masked and stays, e.g. the
    # mysql://smarter:******@db:3306/ that Smarter's SqlConnection.get_connection_string() logs.
    # Alloy's url rule, in smarter-sh/smarter's helm/charts/smarter/values.yaml, skips it the same way.
    ("password-in-url", re.compile(r"://(?P<value>[^:/\s@]+:[^@\s/*][^@\s/]*)@")),
    #
    # The value after a word such as Bearer, token or api_key, if it is 16 or more characters and
    # not a Python call (see NOT_A_CALL):
    #   Authorization: Bearer 9f8e7d6c5b4a3f2e… -> Authorization: Bearer <redacted:token>
    #   "api_key": "AbCdEf0123456789…"           -> "api_key": "<redacted:token>"
    (
        "token",
        re.compile(
            r"(?i)\b(?:bearer|token|apikey|api-key|api_key)[\"' :=]{1,3}"
            + NOT_A_CALL
            + r"(?P<value>[A-Za-z0-9._~+/-]{16,}=*)"
        ),
    ),
    #
    # The value of a password or secret setting, if it is 6 or more characters:
    #   password=hunter22            -> password=<redacted:secret>
    #   "client_secret": "Zx81…"     -> "client_secret": "<redacted:secret>"
    # but not a Python call in a traceback's source line (see NOT_A_CALL), nor the name in
    # Smarter's description of a Secret resource, "Secret: openai_api_key, id: 1": a value is
    # never followed by ", id: <number>".
    (
        "secret",
        re.compile(
            r"(?i)\b(?:password|passwd|pwd|secret|client_secret|access_token|auth_token)[\"']?[ \t]*[:=][ \t]*[\"']?"
            + NOT_A_CALL
            + r"(?P<value>[^\s\"',;&]{6,})(?![^\s\"',;&])(?!,[ \t]*id:[ \t]*\d)"
        ),
    ),
    #
    # An email address: someone@example.com
    # but not the Java class in a scanner's payload, $%7B@java.lang.Runtime@getRuntime(): neither
    # java.lang nor java.util is an internet domain. Alloy's email rule, in smarter-sh/smarter's
    # helm/charts/smarter/values.yaml, skips it the same way (smarter-sh/smarter#1319).
    (
        "email",
        re.compile(
            r"(?<![\w.+-])[A-Za-z0-9._%+-]+@(?!java\.(?:lang|util)\.)"
            r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])"
        ),
    ),
    #
    # An AWS load balancer's or CloudFront's hostname, which identifies the infrastructure:
    #   a1b2c3-123.elb.us-east-2.amazonaws.com, d111111abcdef8.cloudfront.net
    ("aws-host", re.compile(r"\b[\w.-]+\.(?:elb\.[\w-]+\.amazonaws\.com|cloudfront\.net)\b")),
]
"""What to redact, as ``(kind, pattern)``, in order.

See :func:`redact_match`.
"""

# An IPv4 address, 203.0.113.7, or an IPv6 address, 2001:db8::8a2e:370:7334, not inside a longer
# word or number. It also matches some times, 14:04:45, which redact_ip() then keeps.
IP_ADDRESS = re.compile(
    r"(?<![\w.:])(?:(?:\d{1,3}\.){3}\d{1,3}|(?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{1,4})*)(?![\w.:])"
)
"""An IPv4 or IPv6 address, or a time that looks like one.

See :func:`redact_ip`.
"""
KEEP_IPS = {"127.0.0.1", "0.0.0.0", "::1"}  # nosec B104: addresses to keep, not to bind
"""Addresses that say where a server listens, not who connected."""

ALLOY_MARKERS: list[tuple[str, re.Pattern]] = [
    ("email", re.compile(r"<email>")),
    ("credential", re.compile(r"<redacted>")),
]
"""What Grafana Alloy writes in place of a value it redacted, and the kind that it becomes here.

The platform's Helm chart redacts the logs before Loki stores them (``loki.process "redact"`` in smarter's
``helm/charts/smarter/values.yaml``), so a log read from Loki (``pod_log/loki.py``) holds Alloy's markers
instead of the values: ``<email>`` for an email address, ``<redacted>`` for a token, an api key, a JWT, an
AWS key or a password, and ``<ip>`` for any IPv4 address. The first two become this script's own
placeholders, ``<redacted:email>`` and ``<redacted:credential>``, and are counted, because a log that held
one is still a finding: Smarter logged something that it must not. ``<ip>`` is left as it is, and not
counted: Alloy replaces every IPv4 address, the pods' own private addresses too, so it doesn't say that a
person's address was logged.
"""

PLACEHOLDER = re.compile(r"<redacted:(?P<kind>[a-z-]+)>")
"""A placeholder that :func:`redact_match` or :func:`redact_ip` wrote, e.g. ``<redacted:email>``."""

REPORT_NAME = "redactions.json"
"""The report that :func:`main` writes in the folder: where each placeholder is.

E.g. ``{"total": 3, "kinds": {"email": 3}, "files": {"smarter/<pod>.log": {"email": {"count": 3,
"lines": [12, 40, 41]}}}, "expected": {"total": 62, "kinds": {...}, "files": {...}}}``. ``total``,
``kinds`` and ``files`` are the findings; ``expected`` has the same shape and holds the placeholders
of :data:`EXPECTED`, which are not. It names files, kinds and line numbers, never a redacted value.
Its ``.json`` suffix keeps it out of the files that :func:`main` redacts.
"""

EXPECTED: dict[str, set[str]] = {"inventory": {"aws-account-id"}}
"""The kinds of placeholder that are expected in a top-level folder, and are not findings.

``inventory/`` is kubectl's output, not a Smarter log. kubectl prints the AWS account id in every
ECR image name (``describe.txt``'s ``Image:`` lines, ``images.txt``) and in the IRSA role's ARN
(``AWS_ROLE_ARN``), so each run redacts it there, and the count grows with the ReplicaSet history.
The same kind in a pod's log is still a finding.
"""

MAX_LINES = 20
"""The most line numbers that the report lists for one kind in one file; ``count`` has them all."""


def redact_match(match: re.Match, kind: str, counts: collections.Counter) -> str:
    """
    Return one match of a pattern of :data:`PATTERNS`, redacted.

    A pattern with a group named ``value`` redacts only that group, e.g. the password of
    ``password=...``, and leaves a value that an earlier pattern already redacted alone.

    :param match: The match.
    :param kind: What the pattern finds, e.g. ``secret``.
    :param counts: Counts the matches by kind, updated in place.
    :returns: The match's text, with the whole match or its value replaced by ``<redacted:<kind>>``.
    """
    whole = match.group(0)
    if "value" not in match.re.groupindex:
        start = 0
        end = len(whole)
    else:
        value = match.group("value")
        if value.startswith("<redacted"):
            return whole
        # the value's position within the whole match, not within the text.
        start = match.start("value") - match.start()
        end = match.end("value") - match.start()
    counts[kind] += 1
    return f"{whole[:start]}<redacted:{kind}>{whole[end:]}"


def redact_ip(match: re.Match, counts: collections.Counter) -> str:
    """
    Return a match of :data:`IP_ADDRESS`, redacted if it is a public address.

    :param match: The match, which may also be a time such as ``14:04:45``.
    :param counts: Counts the matches by kind, updated in place.
    :returns: ``<redacted:ip-address>``, or the match's text if it isn't a public address.
    """
    value = match.group(0)
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return value
    is_kept = value in KEEP_IPS
    is_internal = address.is_private or address.is_loopback
    if is_kept or is_internal:
        return value
    counts["ip-address"] += 1
    return "<redacted:ip-address>"


def redact(text: str, counts: collections.Counter) -> str:
    """
    Return the text with every match of :data:`PATTERNS` and every public IP address replaced.

    Alloy's markers (:data:`ALLOY_MARKERS`) become placeholders first, so that the patterns below leave the
    values that Alloy already redacted alone.

    :param text: The text of a log.
    :param counts: Counts the matches by kind, e.g. ``email``, updated in place.
    :returns: The text, with each match replaced by ``<redacted:<kind>>``.
    """
    for kind, marker in ALLOY_MARKERS:
        placeholder = f"<redacted:{kind}>"
        text, found = marker.subn(placeholder, text)
        if found:
            counts[kind] += found
    for kind, pattern in PATTERNS:
        # sub() calls the function with each match, and puts what it returns in the match's place.
        replace_match = functools.partial(redact_match, kind=kind, counts=counts)
        text = pattern.sub(replace_match, text)
    replace_ip = functools.partial(redact_ip, counts=counts)
    return IP_ADDRESS.sub(replace_ip, text)


def locate(text: str) -> dict[str, dict]:
    """
    Return where the placeholders in a redacted text are, by kind.

    :param text: A log, after :func:`redact`.
    :returns: E.g. ``{"email": {"count": 3, "lines": [12, 40, 41]}}``, with at most
        :data:`MAX_LINES` line numbers, counted from 1, per kind. Empty if there are none.
    """
    found: dict[str, dict] = {}
    lines = text.splitlines()
    for number, line in enumerate(lines, start=1):
        for match in PLACEHOLDER.finditer(line):
            kind = match.group("kind")
            entry = found.setdefault(kind, {"count": 0, "lines": []})
            entry["count"] += 1
            line_numbers = entry["lines"]
            has_room = len(line_numbers) < MAX_LINES
            is_new_line = line_numbers[-1:] != [number]
            if has_room and is_new_line:
                line_numbers.append(number)
    return found


def read_report(folder: str) -> dict:
    """
    Return the report that :func:`main` wrote in a folder of logs.

    :param folder: The folder of logs, or an empty string.
    :returns: The report (see :data:`REPORT_NAME`), or an empty dict if there is none or it can't
        be read. Its ``total`` is 0 when nothing was redacted.
    """
    if not folder:
        return {}
    path = pathlib.Path(folder) / REPORT_NAME
    try:
        text = path.read_text(encoding="utf-8")
        report = json.loads(text)
    except (OSError, ValueError):
        return {}
    if not isinstance(report, dict):
        return {}
    return report


def _log_files(folder: pathlib.Path) -> list[pathlib.Path]:
    """
    List every ``.log`` and ``.txt`` file under a folder, at any depth.

    :param folder: The folder, e.g. the one ``download-logs.sh`` wrote.
    :returns: The files, sorted, e.g. ``smarter/<pod>.log`` and ``inventory/pods.txt``.
    """
    files = []
    for path in folder.rglob("*"):
        is_log = path.suffix in (".log", ".txt")
        if is_log and path.is_file():
            files.append(path)
    files.sort()
    return files


def _redact_file(path: pathlib.Path) -> str:
    """
    Redact one file in place.

    :param path: The file.
    :returns: Its redacted text.
    """
    # errors="replace" turns bytes that aren't UTF-8 into "�" rather than failing on them.
    original = path.read_text(encoding="utf-8", errors="replace")
    text = redact(original, collections.Counter())
    path.write_text(text, encoding="utf-8")
    return text


def is_expected(relative_path: str, kind: str) -> bool:
    """
    Say whether a placeholder is expected where it is, and so not a finding (see :data:`EXPECTED`).

    :param relative_path: The file, relative to the log folder, e.g. ``inventory/images.txt``.
    :param kind: The placeholder's kind, e.g. ``aws-account-id``.
    :returns: True if the file's top-level folder expects that kind.
    """
    top_folder = relative_path.split("/", 1)[0]
    expected_kinds = EXPECTED.get(top_folder, set())
    return kind in expected_kinds


def _section(total: collections.Counter, where: dict[str, dict]) -> dict:
    """
    Return one section of the report: its count, its kinds and its files.

    :param total: The placeholders, by kind.
    :param where: Where they are, by file.
    :returns: E.g. ``{"total": 3, "kinds": {"email": 3}, "files": {...}}``.
    """
    kinds = dict(sorted(total.items()))
    return {"total": sum(total.values()), "kinds": kinds, "files": where}


def _write_report(folder: pathlib.Path, findings: dict, expected: dict) -> dict:
    """
    Write :data:`REPORT_NAME` in the folder.

    :param folder: The folder of logs.
    :param findings: The section of the findings, from :func:`_section`.
    :param expected: The section of the expected placeholders, from :func:`_section`.
    :returns: The report that was written.
    """
    report = dict(findings)
    report["expected"] = expected
    report_json = json.dumps(report, indent=2)
    report_path = folder / REPORT_NAME
    report_path.write_text(report_json + "\n", encoding="utf-8")
    return report


def _summary(total: collections.Counter) -> str:
    """
    Describe the placeholders of every file, for the workflow's log.

    :param total: The placeholders, by kind.
    :returns: E.g. ``email 3, token 1``, or ``nothing``.
    """
    parts = []
    for kind, count in sorted(total.items()):
        parts.append(f"{kind} {count}")
    if not parts:
        return "nothing"
    return ", ".join(parts)


def main() -> int:
    """
    Redact every ``*.log`` and ``*.txt`` file under the folder named on the command line, in place.

    Writes :data:`REPORT_NAME` in the folder, and prints only the number of files and of
    placeholders of each kind, never a match. When there are findings it also prints a GitHub
    Actions ``::warning::``, because each one is a finding (see the module's docstring). The
    placeholders of :data:`EXPECTED` are printed on their own line, and never warn.

    :returns: 0, or 1 if the folder doesn't exist.
    """
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("folder", help="the folder of downloaded logs, e.g. the one download-logs.sh wrote")
    args = parser.parse_args()
    folder = pathlib.Path(args.folder)
    if not folder.is_dir():
        print(f"pod_log/redact.py: {folder} is not a folder", file=sys.stderr)
        return 1
    # the findings of every file, by kind, e.g. {"email": 3}, and where they are, by file, e.g.
    # {"smarter/<pod>.log": {"email": {"count": 3, "lines": [...]}}}.
    total: collections.Counter = collections.Counter()
    where: dict[str, dict] = {}
    # the same for the placeholders that EXPECTED says are not findings.
    expected_total: collections.Counter = collections.Counter()
    expected_where: dict[str, dict] = {}
    files = _log_files(folder)
    for path in files:
        text = _redact_file(path)
        # counted from the placeholders in the redacted text, so that running the script twice
        # on the same folder reports the same thing.
        found = locate(text)
        relative_path = path.relative_to(folder).as_posix()
        for kind, entry in found.items():
            if is_expected(relative_path, kind):
                file_entries = expected_where.setdefault(relative_path, {})
                file_entries[kind] = entry
                expected_total[kind] += entry["count"]
            else:
                file_entries = where.setdefault(relative_path, {})
                file_entries[kind] = entry
                total[kind] += entry["count"]
    findings = _section(total, where)
    expected = _section(expected_total, expected_where)
    report = _write_report(folder, findings, expected)
    summary = _summary(total)
    print(f"redacted {len(files)} file(s): {summary}")
    if expected_total:
        expected_summary = _summary(expected_total)
        print(f"expected, not findings: {expected_summary}")
    if total:
        print(
            f"::warning::{report['total']} redaction(s) in {len(where)} log(s): Smarter's logs must not hold "
            f"credentials or personal data, so each one is a finding to investigate (see {REPORT_NAME})."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
