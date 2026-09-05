"""Agent-specific strings (OpenCode). The only place these literals live."""

AGENT_LAUNCH = "clear && opencode; exit\n"  # `; exit` ends the remote shell on quit
AGENT_RECONNECT = "clear && opencode -c; exit\n"  # `-c` unverified on 1.18.29; see spec
AGENT_CONFIG_FILE = "opencode.json"
HERDR_AGENT = "opencode"
