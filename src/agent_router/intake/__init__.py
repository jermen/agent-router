"""From a request to what a run may be shown and how risky it is (ADR 0015).

``context`` reads the request's sources through the broker and makes the run's
``TaskContext``; ``classify`` asks a qualified, eligible model for a claim;
``assess`` decides the run's risk from the claim, the policy's floors and what
is missing, and decides it again on a plan or a diff.
"""
