"""Per-tool execution policies and validation."""

from collections.abc import Mapping

from .config import get_logger, load_config

ACTION_TOOL_NAMES = (
    "execute_command",
    "read_file",
    "edit_file",
    "web_search",
    "browser",
    "inspect_image",
    "speech_to_text",
    "text_to_speech",
    "text_to_image",
    "share_file",
    "process",
    "subagent",
)

ACTION_TOOL_LABELS = {
    "execute_command": "Run commands",
    "read_file": "Read files",
    "edit_file": "Edit files",
    "web_search": "Search the web",
    "browser": "Use the browser",
    "inspect_image": "Inspect images",
    "speech_to_text": "Transcribe audio",
    "text_to_speech": "Synthesize speech",
    "text_to_image": "Generate images",
    "share_file": "Share files",
    "process": "Run background processes",
    "subagent": "Spawn subagents",
}

ACTION_TOOL_DESCRIPTIONS = {
    "execute_command": "Run shell commands with the workspace's files",
    "read_file": "Read files and directories",
    "edit_file": "Create and edit files",
    "web_search": "Search the web for information",
    "browser": "Open web pages, click, and type in them",
    "inspect_image": "Look at image files",
    "speech_to_text": "Transcribe audio recordings",
    "text_to_speech": "Speak a response out loud",
    "text_to_image": "Generate images from a description",
    "share_file": "Deliver files for you to download",
    "process": "Run long-lived background processes",
    "subagent": "Spawn helper agents that work in parallel",
}

# Workflow tools never gate: they only shape the conversation or the
# harness itself, they do not act on the host or the outside world.
WORKFLOW_TOOL_NAMES = frozenset({"think", "ask_user", "wait_for", "review_work"})
PERMISSION_VALUES = ("allow", "ask", "deny")
DEFAULT_TOOL_PERMISSIONS = {name: "ask" for name in ACTION_TOOL_NAMES}


def normalize_tool_permissions(value: object) -> dict[str, str]:
    """Validate a saved permission map and fill unspecified tools with Ask.

    Unknown tool names are dropped with a warning instead of raising,
    so a config written by a newer version cannot brick an older
    build's settings saves; invalid values and non-mappings still
    raise.
    """
    if not isinstance(value, Mapping):
        # Paired with the ValueError catch below: a wrong-shaped config
        # value is a value error, not a caller programming error.
        raise ValueError("tool_permissions must be an object.")  # noqa: TRY004
    permissions = dict(DEFAULT_TOOL_PERMISSIONS)
    logger = get_logger()
    for name, policy in value.items():
        if policy not in PERMISSION_VALUES:
            raise ValueError(
                f"Permission for {name} must be one of: {', '.join(PERMISSION_VALUES)}."
            )
        if name not in permissions:
            logger.warning("Unknown permission tool '%s' dropped.", name)
            continue
        permissions[name] = policy
    return permissions


def load_tool_permissions() -> dict[str, str]:
    """Return the validated user tool permissions with Ask as the fallback."""
    config = load_config()
    saved = config.get("tool_permissions", {})
    try:
        return normalize_tool_permissions(saved)
    except ValueError:
        get_logger().error("Invalid tool_permissions setting; using Ask for all tools.")
        return dict(DEFAULT_TOOL_PERMISSIONS)


def permission_for(tool_name: str) -> str:
    """Return the configured policy for an action tool.

    Tools outside the action list run ungated; an unknown non-workflow
    tool most likely means a new capability missed its registration in
    ACTION_TOOL_NAMES, so that case is logged instead of silently
    bypassing the Ask/Deny system.
    """
    if tool_name in WORKFLOW_TOOL_NAMES:
        return "allow"
    if tool_name not in ACTION_TOOL_NAMES:
        get_logger().warning(
            "Tool '%s' is not in ACTION_TOOL_NAMES; it runs without a"
            " permission policy. Add it there and to the bundled"
            " tool_permissions defaults.",
            tool_name,
        )
        return "allow"
    return load_tool_permissions().get(tool_name, "ask")
