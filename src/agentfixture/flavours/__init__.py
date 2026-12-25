"""Vendor flavours that ship with agentfixture: vendor-style tools over the built-in engines.

Each one is described as "compatible with" the vendor and isn't affiliated with or endorsed by it.
"""

from .salesforce import salesforce_compatible
from .slack import slack_compatible
from .teams import teams_compatible

__all__ = ["salesforce_compatible", "slack_compatible", "teams_compatible"]
