"""ClipStudio's connector for Claude Desktop: a stateless MCP server (stdio) that forwards every tool call
to the running app over 127.0.0.1 with the token from the app's data folder. It opens no database and
runs no jobs; the app is the only writer."""
