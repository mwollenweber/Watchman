"""The "brand" search: find names that imitate a client's domain.

A brand search's criteria is the label of the client's domain, "example" for
example.com. Each new domain or certificate hostname is reduced to its
registrable domain (login.examp1e.net -> examp1e.net) and that domain's label
is compared with the criteria:

  same name   the same label under another TLD (example.net)
  lookalike   the same label once lookalike characters are undone
              (examp1e.net, exаmple.com with a Cyrillic a) or hyphens removed
              (ex-ample.com), or within a small edit distance, where swapping two neighbouring
              letters counts as one edit (exampel.com): one edit for labels
              of 5 to 7 characters, two for longer ones. Shorter labels have
              too many neighbours, so edits don't count for them.
  contains    the label appears inside the name (example-login.com,
              example.com.evil.net). Only for labels of 5 or more characters.

Labels of 5 or more characters are also looked for in the subdomains, with the
same lookalike tests: examp1e.evil.com and paypa1-login.web.app are where
much phishing sits. Hosting platforms on the public suffix list's private
section count as suffixes, so examp1e.azurewebsites.net is a domain of its
own rather than a subdomain of azurewebsites.net.

Names under the client's own domains are never matches. Without that, every
certificate the client issues for itself would be one.
"""

import unicodedata
from functools import lru_cache

import tldextract
from rapidfuzz.distance import OSA

REASON_SAME = "same name"
REASON_LOOKALIKE = "lookalike"
REASON_CONTAINS = "contains"

MIN_FUZZY_LENGTH = 5
MIN_CONTAINS_LENGTH = 5

# The bundled copy of the public suffix list. Nothing is fetched at run time.
# Private suffixes (azurewebsites.net, github.io, web.app...) included, since
# each name under one belongs to a different customer of that platform.
_extract = tldextract.TLDExtract(
    suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True
)

# Characters commonly swapped in for a Latin letter. Not the full Unicode
# confusables table: these are the ones that survive in domain names.
_CONFUSABLES = str.maketrans(
    {
        "0": "o",
        "1": "l",
        "3": "e",
        "4": "a",
        "5": "s",
        "7": "t",
        "а": "a",  # Cyrillic
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "у": "y",
        "х": "x",
        "і": "i",
        "ј": "j",
        "ѕ": "s",
        "һ": "h",
        "ԁ": "d",
        "ԛ": "q",
        "ԝ": "w",
        "к": "k",
        "м": "m",
        "т": "t",
        "в": "b",
        "н": "h",
        "α": "a",  # Greek
        "ο": "o",
        "ρ": "p",
        "ν": "v",
        "ι": "i",
        "κ": "k",
        "τ": "t",
        "υ": "u",
        "ε": "e",
        "ı": "i",  # dotless i
        "ł": "l",
        "ø": "o",
        "đ": "d",
        "ß": "b",
    }
)


def skeleton(label):
    """`label` with punycode decoded, accents dropped and lookalike characters
    replaced by the letters they imitate."""
    label = label.lower()
    if label.startswith("xn--"):
        try:
            label = label.encode("ascii").decode("idna")
        except UnicodeError:
            pass
    label = "".join(
        ch for ch in unicodedata.normalize("NFKD", label) if not unicodedata.combining(ch)
    )
    return label.translate(_CONFUSABLES)


def brand_label(domain):
    """The label a brand search uses for a client's domain: example.co.uk -> example."""
    return _extract((domain or "").lower()).domain


@lru_cache(maxsize=200000)
def split_name(name):
    """(registrable domain, its label, skeleton of the label, skeleton of the
    name without the public suffix, the subdomain's labels as
    (label, skeleton) pairs)."""
    name = name.lower().strip(".")
    if name.startswith("*."):
        name = name[2:]
    parts = _extract(name)
    registrable = parts.top_domain_under_public_suffix
    if not registrable:
        return "", "", "", "", ()
    sub_labels = tuple(
        (label, skeleton(label)) for label in parts.subdomain.split(".") if label
    )
    rest = ".".join([s for _, s in sub_labels] + [skeleton(parts.domain)])
    return registrable, parts.domain, skeleton(parts.domain), rest, sub_labels


class BrandMatcher:
    def __init__(self, label, own_domains=()):
        self.raw_label = label.strip().lower()
        self.label = skeleton(self.raw_label)
        self.own_domains = frozenset(d.lower() for d in own_domains if d)
        length = len(self.label)
        if length < MIN_FUZZY_LENGTH:
            self.max_distance = 0
        elif length <= 7:
            self.max_distance = 1
        else:
            self.max_distance = 2
        self.match_contains = length >= MIN_CONTAINS_LENGTH

    def check(self, name):
        """Why `name` matches, or None if it doesn't."""
        if not self.label:
            return None
        registrable, raw_label, label, rest, sub_labels = split_name(name)
        if not registrable or registrable in self.own_domains:
            return None
        if raw_label == self.raw_label:
            return REASON_SAME
        if self._looks_like(label):
            return REASON_LOOKALIKE
        if not self.match_contains:
            return None
        # Subdomains: the brand itself there is "contains", as before; an
        # imitation of it is a lookalike
        for raw_sub, sub in sub_labels:
            if raw_sub == self.raw_label:
                return REASON_CONTAINS
            if self._looks_like(sub):
                return REASON_LOOKALIKE
        if self.label in rest:
            return REASON_CONTAINS
        return None

    def _looks_like(self, label):
        # `label` is a skeleton
        if label == self.label or label.replace("-", "") == self.label:
            return True
        return bool(self.max_distance) and (
            OSA.distance(label, self.label, score_cutoff=self.max_distance)
            <= self.max_distance
        )
