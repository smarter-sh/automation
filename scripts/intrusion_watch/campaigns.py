#!/usr/bin/env python3
"""Remember the scanners that probed the platform before, so that each burst can say whether it is back.

Botnets change addresses all the time, but a scanner keeps its list of paths. A :class:`Campaign` is
one such list, with what else is known of it: the networks (/16) it came from, its user agents, when
it was first and last seen, and how often. A new burst belongs to a campaign when it probed mostly
the same paths (:func:`similarity`), and starts a new one otherwise.

The campaigns are saved in a small JSON file, :class:`State`, which the workflow keeps in the
Actions cache. A pull request's workflow from a fork can read this repository's caches, so the state
holds no address: only paths (which the scanner chose), networks, user agents and counts.

The same file remembers which shortcomings were already handed to Claude Code for review
(``reviewed``), so that one shortcoming is reviewed once a week, not every six hours.

It uses only Python's standard library: ``json`` reads and writes the file, ``hashlib`` names a new
campaign, and ``dataclasses`` writes the classes.
"""

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

SAME_CAMPAIGN = 0.5
"""The least :func:`similarity` of a burst's paths to a campaign's for the burst to belong to it."""

SAME_CAMPAIGN_SAME_NETWORK = 0.3
"""The least similarity that suffices when the burst also came from one of the campaign's networks."""

MIN_PATHS_FOR_OVERLAP = 8
"""The fewest paths in both lists for :func:`similarity` to compare them by the shorter list."""

MIN_PATHS_TO_FINGERPRINT = 3
"""The fewest distinct paths that identify a scanner: ``/.env`` alone is every scanner's first try."""

MAX_PATHS = 300
"""The most paths a campaign keeps."""

MAX_NETWORKS = 40
"""The most networks a campaign keeps."""

MAX_AGENTS = 10
"""The most user agents a campaign keeps."""

MAX_CAMPAIGNS = 300
"""The most campaigns the state keeps; the ones seen longest ago are forgotten first."""

REVIEW_AGAIN_AFTER = timedelta(days=7)
"""How long a shortcoming that was reviewed is not reviewed again."""


@dataclass
class Campaign:
    """One scanner's list of paths, and what is known of it."""

    id: str
    """A short, stable name, e.g. ``C-3fa2c1``."""

    first_seen: str
    """When it was first seen, as an ISO 8601 time in UTC."""

    last_seen: str
    """When it was last seen."""

    sightings: int = 0
    """How many bursts it sent."""

    requests: int = 0
    """How many probes, in all."""

    paths: list[str] = field(default_factory=list)
    """The paths it probed, sorted."""

    networks: list[str] = field(default_factory=list)
    """The networks (/16) it came from."""

    agents: list[str] = field(default_factory=list)
    """The user agents it sent."""

    categories: list[str] = field(default_factory=list)
    """What it probed for."""


@dataclass
class State:
    """What the intrusion watch remembers between runs."""

    campaigns: list[Campaign] = field(default_factory=list)
    """Every campaign seen, the most recently seen last."""

    reviewed: dict[str, str] = field(default_factory=dict)
    """Each shortcoming's signature, e.g. ``unrecognized:php``, and when Claude Code last reviewed it."""


@dataclass
class Sighting:
    """What one burst tells of its campaign."""

    campaign: Campaign
    """The campaign, already updated with the burst."""

    is_new: bool
    """Whether the burst started it."""

    previous_last_seen: str
    """When the campaign was seen before this burst, or an empty string for a new one."""

    previous_sightings: int
    """How many bursts it had sent before this one."""


def load_state(path: Path) -> State:
    """
    Read the saved state, or start afresh.

    :param path: The state's file, which the Actions cache restored, or which does not exist yet.
    :returns: The state; an empty one if the file is missing or unreadable.
    """
    if not path.is_file():
        return State()
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except ValueError:
        print("::warning::The intrusion watch's saved state could not be read, so it starts afresh.")
        return State()
    campaigns = []
    for campaign_data in data.get("campaigns", []):
        try:
            campaigns.append(Campaign(**campaign_data))
        except TypeError:
            continue
    reviewed = data.get("reviewed") or {}
    return State(campaigns=campaigns, reviewed=reviewed)


def save_state(state: State, path: Path) -> None:
    """
    Write the state, for the Actions cache to keep.

    :param state: The state.
    :param path: The file to write; its folder is created.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    data = asdict(state)
    text = json.dumps(data, indent=2)
    path.write_text(text + "\n", encoding="utf-8")


def similarity(first: list[str], second: list[str]) -> float:
    """
    Measure how alike two lists of paths are.

    Two long lists are alike when most of the shorter one is in the longer one: a scanner often sends
    only part of its list, and a campaign keeps only :data:`MAX_PATHS` of its paths. Two short lists
    must share most of all their paths, or every burst that asks for ``/.env`` would be one campaign.

    :param first: Paths.
    :param second: Paths.
    :returns: From 0, nothing in common, to 1, the same paths.
    """
    first_set = set(first)
    second_set = set(second)
    common = first_set & second_set
    shorter = min(len(first_set), len(second_set))
    if shorter >= MIN_PATHS_FOR_OVERLAP:
        return len(common) / shorter
    union = first_set | second_set
    if not union:
        return 0.0
    return len(common) / len(union)


def can_fingerprint(paths: list[str]) -> bool:
    """
    Tell whether a burst probed enough distinct paths to tell its scanner from others.

    :param paths: The burst's distinct paths.
    :returns: True if there are at least :data:`MIN_PATHS_TO_FINGERPRINT`.
    """
    return len(paths) >= MIN_PATHS_TO_FINGERPRINT


def find_campaign(state: State, paths: list[str], networks: list[str]) -> Campaign | None:
    """
    Find the campaign that a burst belongs to.

    :param state: The saved campaigns.
    :param paths: The burst's paths.
    :param networks: The networks it came from, if known.
    :returns: The most similar campaign that is similar enough, or None.
    """
    best = None
    best_score = 0.0
    for campaign in state.campaigns:
        score = similarity(paths, campaign.paths)
        shares_network = bool(set(networks) & set(campaign.networks))
        if not shares_network and not can_fingerprint(paths):
            continue
        threshold = SAME_CAMPAIGN_SAME_NETWORK if shares_network else SAME_CAMPAIGN
        if score >= threshold and score > best_score:
            best = campaign
            best_score = score
    return best


def new_campaign_id(paths: list[str], first_seen: str) -> str:
    """
    Name a new campaign.

    :param paths: Its first burst's paths.
    :param first_seen: When it was first seen.
    :returns: e.g. ``C-3fa2c1``.
    """
    text = first_seen + "\n" + "\n".join(paths)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return "C-" + digest[:6]


def merged(old: list[str], new: list[str], limit: int) -> list[str]:
    """
    Add new values to a list, keeping it sorted and short.

    :param old: The kept values.
    :param new: The values to add.
    :param limit: The most values to keep.
    :returns: The values, sorted, at most ``limit``.
    """
    values = set(old) | set(new)
    ordered = sorted(values)
    return ordered[:limit]


def record(  # pylint: disable=too-many-arguments
    state: State,
    seen_at: str,
    paths: list[str],
    networks: list[str],
    agents: list[str],
    categories: list[str],
    requests: int,
) -> Sighting:
    """
    Record a burst in its campaign, or in a new one.

    :param state: The saved campaigns; changed in place.
    :param seen_at: When the burst started, as an ISO 8601 time.
    :param paths: The burst's paths.
    :param networks: The networks it came from, if known.
    :param agents: Its user agents, if known.
    :param categories: What it probed for.
    :param requests: How many probes it sent.
    :returns: The sighting: the campaign, and what was known of it before.
    """
    campaign = find_campaign(state, paths, networks)
    if campaign is None:
        campaign_id = new_campaign_id(paths, seen_at)
        campaign = Campaign(id=campaign_id, first_seen=seen_at, last_seen=seen_at)
        sighting = Sighting(campaign=campaign, is_new=True, previous_last_seen="", previous_sightings=0)
    else:
        state.campaigns.remove(campaign)
        sighting = Sighting(
            campaign=campaign,
            is_new=False,
            previous_last_seen=campaign.last_seen,
            previous_sightings=campaign.sightings,
        )
    campaign.last_seen = max(campaign.last_seen, seen_at)
    campaign.first_seen = min(campaign.first_seen, seen_at)
    campaign.sightings += 1
    campaign.requests += requests
    campaign.paths = merged(campaign.paths, paths, MAX_PATHS)
    campaign.networks = merged(campaign.networks, networks, MAX_NETWORKS)
    campaign.agents = merged(campaign.agents, agents, MAX_AGENTS)
    campaign.categories = merged(campaign.categories, categories, MAX_PATHS)
    state.campaigns.append(campaign)
    forget_oldest(state)
    return sighting


def forget_oldest(state: State) -> None:
    """
    Keep at most :data:`MAX_CAMPAIGNS` campaigns, forgetting those seen longest ago.

    :param state: The state; changed in place.
    """
    excess = len(state.campaigns) - MAX_CAMPAIGNS
    if excess > 0:
        state.campaigns.sort(key=campaign_last_seen)
        del state.campaigns[:excess]


def campaign_last_seen(campaign: Campaign) -> str:
    """
    Give a campaign's last sighting, for ``sort()``.

    :param campaign: A campaign.
    :returns: Its ``last_seen``.
    """
    return campaign.last_seen


def due_for_review(state: State, signatures: list[str], now: datetime) -> list[str]:
    """
    Choose the shortcomings that Claude Code has not reviewed in the last :data:`REVIEW_AGAIN_AFTER`.

    :param state: The saved state.
    :param signatures: This period's shortcomings, e.g. ``unrecognized:php``.
    :param now: The current time, in UTC.
    :returns: The signatures due, in the given order.
    """
    due = []
    for signature in signatures:
        reviewed_at = state.reviewed.get(signature)
        if not reviewed_at:
            due.append(signature)
            continue
        try:
            last_review = datetime.fromisoformat(reviewed_at)
        except ValueError:
            due.append(signature)
            continue
        if now - last_review >= REVIEW_AGAIN_AFTER:
            due.append(signature)
    return due


def mark_reviewed(state: State, signatures: list[str], now: datetime) -> None:
    """
    Remember that Claude Code reviewed these shortcomings now.

    :param state: The state; changed in place.
    :param signatures: The shortcomings reviewed.
    :param now: The current time, in UTC.
    """
    for signature in signatures:
        state.reviewed[signature] = now.isoformat()
