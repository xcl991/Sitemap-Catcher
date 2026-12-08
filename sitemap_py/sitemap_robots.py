"""Aturan robots.txt untuk SitemapBot dan pengaturan jarak permintaan per origin."""

import re
from concurrent.futures import CancelledError
from string import ascii_letters, digits
from threading import Lock, TIMEOUT_MAX
from time import monotonic
from urllib.parse import quote, urlsplit


UNRESERVED = frozenset(ascii_letters + digits + "-._~")


def _comparison_text(value):
    def normalize_escape(match):
        char = chr(int(match[0][1:], 16))
        return char if char in UNRESERVED else match[0].upper()

    encoded = quote(value, safe="/:?@!&'()+,;=-._~%")
    return re.sub(r"%[a-fA-F0-9]{2}", normalize_escape, encoded)


class Rule:
    def __init__(self, pattern, allow):
        self.pattern = pattern
        self.allow = allow
        self.exact = pattern.endswith("$")
        literal = pattern[:-1] if self.exact else pattern
        self.pieces = tuple(_comparison_text(part) for part in literal.split("*"))
        canonical = "*".join(self.pieces) + ("$" if self.exact else "")
        self.priority = len(re.sub(r"%[a-fA-F0-9]{2}", "x", canonical))

    def matches(self, target):
        first, *rest = self.pieces
        if not target.startswith(first):
            return False
        if not rest:
            return not self.exact or len(target) == len(first)
        position = len(first)
        limit = len(target)
        if self.exact:
            suffix = rest.pop()
            if not target.endswith(suffix):
                return False
            limit -= len(suffix)
            if position > limit:
                return False
        for piece in rest:
            if piece:
                index = target.find(piece, position, limit)
                if index < 0:
                    return False
                position = index + len(piece)
        return True


class RobotsRules:
    def __init__(self):
        self.rules = []
        self.delay = 0.0

    def disallowed(self, url):
        parts = urlsplit(url)
        if parts.path == "/robots.txt" and not parts.query:
            return None
        target = _comparison_text((parts.path or "/") + ("?" + parts.query if parts.query else ""))
        for rule in self.rules:
            if rule.matches(target):
                return None if rule.allow else rule.pattern
        return None


def parse_robots(lines, add_sitemap):
    wildcard = RobotsRules()
    specific = RobotsRules()
    has_specific = False
    selected = None
    started_rules = False
    for line in lines:
        key, sep, value = line.partition("#")[0].partition(":")
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "sitemap":
            add_sitemap(value)
        elif key == "user-agent":
            if started_rules:
                selected = None
                started_rules = False
            if value.lower() == "sitemapbot":
                selected = specific
                has_specific = True
            elif value == "*" and selected is None:
                selected = wildcard
        elif key in ("allow", "disallow", "crawl-delay"):
            started_rules = True
            if selected is None:
                continue
            if key == "crawl-delay":
                if re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", value):
                    selected.delay = max(selected.delay, min(float(value), int(TIMEOUT_MAX) - 1))
            elif value.startswith(("/", "*")):
                selected.rules.append(Rule(value, key == "allow"))
    result = specific if has_specific else wildcard
    result.rules.sort(key=lambda rule: (rule.priority, rule.allow), reverse=True)
    return result


class RobotsDenied(ValueError):
    pass


class RobotsGate:
    """Share known policies across workers; reserve each actual request start under a lock."""

    def __init__(self, cancelled, ignore=False):
        self.cancelled = cancelled
        self.ignore = ignore
        self.rules = {}
        self.last_start = {}
        self.lock = Lock()

    def install(self, origin, rules):
        if rules.rules or rules.delay:
            with self.lock:
                self.rules[origin] = rules
                # The robots fetch may have retried or redirected. Its completion
                # gives a conservative baseline for the first paced request.
                if rules.delay:
                    self.last_start[origin] = monotonic()

    def before_request(self, url):
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        with self.lock:
            rules = self.rules.get(origin)
        if self.cancelled.is_set():
            raise CancelledError()
        if not rules:
            return
        denied = None if self.ignore else rules.disallowed(url)
        if denied:
            raise RobotsDenied(f"Ditolak oleh {origin}/robots.txt (Disallow: {denied})")
        if rules.delay:
            while not self.cancelled.is_set():
                with self.lock:
                    now = monotonic()
                    wait = self.last_start[origin] + rules.delay - now
                    if wait <= 0:
                        self.last_start[origin] = now
                        return
                self.cancelled.wait(wait)
            raise CancelledError()
