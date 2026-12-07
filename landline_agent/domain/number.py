"""Minimal number handling on the agent side.

The hub is the final authority on what can be dialled (format, emergency
numbers, per-client grants).  The agent needs a stable normalized form so
that allowlist entries and approval tickets compare equal no matter how the
number was typed, and it refuses the obviously wrong kinds early, so a human
is never asked to approve something that only looks like a local number.

  - only ASCII digits are dialled: full-width digits are folded (NFKC), any
    other script's digits make the number invalid (the approver would see
    one thing and the line would get another)
  - "+886 (0)2 ..." loses the "(0)" instead of turning into "002..."
  - 00 / 01x international prefixes, short codes and premium-rate 0204/0209
    never pass as a regular number
"""
import re
import unicodedata

# A Taiwan number with area code: 9 or 10 digits, never 00 (international prefix).
REGULAR_TW = re.compile(r"0[1-9][0-9]{7,8}")
PREMIUM_TW = re.compile(r"020[49][0-9]*")


def normalize(raw: str, country_code: str = "886") -> str:
    s = unicodedata.normalize("NFKC", raw or "")
    if any(ch.isdigit() and ch not in "0123456789" for ch in s):
        return ""
    d = re.sub(r"[^0-9]", "", s)
    if d.startswith("00" + country_code):
        d = d[2:]
    if d.startswith(country_code):
        rest = d[len(country_code):]
        if rest.startswith("0"):        # "+886 (0)7 123 4567"
            rest = rest[1:]
        d = "0" + rest
    return d


def is_regular(number: str) -> bool:
    return bool(REGULAR_TW.fullmatch(number)) and not PREMIUM_TW.fullmatch(number)
