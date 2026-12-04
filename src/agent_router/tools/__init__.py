"""Tools of MCP servers, for the router's own reads and for the runtimes it starts.

The policy says what a capability is made of (``contracts.tools.ToolRule``).
This package says what follows from it on one machine:

* ``rules``: which tools a profile may be given in a run, by the rules the run
  is pinned to and the operator still stands by.
* ``inventory``: what an endpoint really serves, asked of the endpoint.
* ``surface``: whether an endpoint may be used for a profile at all. An
  endpoint that serves more than the profile may have is not used.
* ``broker``: one call, decided, made, recorded and returned as untrusted
  content. The router's own reads and the runtimes without a client of their
  own go through it.
* ``projection``: the MCP configuration of a native client for one run, with
  no credential in it.
* ``conformance`` and ``gateway``: the checks of an installation, and the
  fragments that put the router behind an existing GridCTL gateway.

There is no gateway in here and none is needed: an endpoint is the user's
GridCTL stack for a profile or a server bound directly, and both are judged by
the same rules (ADR 0012).
"""
