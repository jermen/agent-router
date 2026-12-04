"""What runs on the client's side of the router: explicit activation and the installed entries.

Nothing here decides anything about a run. ``activation`` says whether a
submitted prompt asks for routing. ``hook`` is the program a client runs for
every submitted prompt, ``deadline`` is the time it gives itself, and
``routing`` turns a match into a request and hands it to the router.
``install`` owns the one entry this project writes into a client's
configuration. The router decides the rest (ADR 0002, ADR 0011).

This package imports nothing when it is imported. ``hook`` runs for every
prompt of every session, and an ordinary prompt loads neither the contracts
nor anything else it does not use.
"""
