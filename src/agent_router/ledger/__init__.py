"""The router's durable state: runs, their dispatches, artifacts and workspaces.

``store`` keeps the ledger of runs in the usage store's file (one transaction
for a dispatch's place in the budget and its record), ``artifacts`` keeps what
runs produce by digest, and ``workspaces`` gives each dispatch the directory it
works in and puts the writers' work together on the run's branch.
"""
