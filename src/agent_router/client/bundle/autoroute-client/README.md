# autoroute-client

The client side of the agent router for Claude Code and Codex: one command,
`autoroute`, as an ai-rulez command definition. Version and tested versions:
`manifest.toml`.

A project gets it in three steps. Each has one writer, and none of them
touches what another wrote.

1. Copy this directory into the project and include it. The copy comes with
   the router, so it is the bundle that router was tested with:

   ```sh
   agent-router client bundle --to vendor/autoroute-client
   ```

   ```toml
   # .ai-rulez/config.toml of the project
   [[includes]]
   name = "autoroute-client"
   source = "vendor/autoroute-client"
   include = ["commands"]
   ```

2. Declare the hook in the same file. An include brings content only, so the
   project says it itself, once for each client:

   ```toml
   [[hooks]]
   event = "UserPromptSubmit"
   targets = ["claude"]

   [[hooks.hooks]]
   command = "agent-router-hook --client claude-code --bundle-version 0.1.0"
   timeout = 30

   [[hooks]]
   event = "UserPromptSubmit"
   targets = ["codex"]

   [[hooks.hooks]]
   command = "agent-router-hook --client codex --bundle-version 0.1.0"
   timeout = 30
   ```

   Then `ai-rulez generate` writes the command and the hook entries.

   The hook hands tasks to the router's default installation, or to the one
   `AGENT_ROUTER_CONFIG_DIR` names. To name one in the file, add
   `--config-dir <directory>` to both lines, and give the same directory to
   step 3 as `--dir`.

3. Give the session the tools to follow a run: `agent-router client install`
   for the direct MCP entry, or the gateway's own entry.

`agent-router client status` shows what is set up. The whole of it, with the
syntax each client accepts and what was proven per version, is in
`docs/clients.md` of the agent-router repository.
