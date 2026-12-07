"""The documents of the gate comparison: what makes one unreadable."""


class Unreadable(ValueError):
    """A document, a table or a gate script that its reader cannot read in full. The reason says why."""
