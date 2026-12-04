"""The evaluation suite: a corpus of cases, what a model answered, and what follows from it.

``corpus`` reads a corpus and holds it against its manifest. ``judge`` decides
an answer by rules, never by a model. ``subject`` is what answers a case,
``runner`` asks and records, ``report`` counts, and ``qualify`` says which
model may have which role, by the thresholds that were written down first
(ADR 0013, ``docs/evaluation.md``).
"""
