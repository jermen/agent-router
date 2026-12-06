"""Trusted validation: the checks a project requires, run or read by the router (ADR 0020).

A model's word that a check passed is no evidence. Evidence is what the
trusted runner (``runner``) produced for an exact revision, or what an
external CI job reported for it (``ci``), and an infrastructure plan is
counted by the router itself (``terraform``).
"""
