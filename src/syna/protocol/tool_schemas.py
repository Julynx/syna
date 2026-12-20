"""JSON Schema generation for tools registered in Syna.

Generates OpenAPI / OpenAI-compatible tool specifications for OpenRouter from
Python function metadata and docstrings in tools.py.
"""

import re
from typing import Any

from ..capabilities.editor import ARGUMENT_SCHEMA_OVERRIDES
from ..runtime import host_shell_is_legacy_powershell
from .inspect_module import get_function_metadata

ARG_DOCSTRING_PATTERN = re.compile(
    r"^\s*-\s*[`'\"]?(\w+)[`'\"]?\s*(?:\([^)]*\))?\s*(?::\s*(.*))?$",
    re.MULTILINE,
)


def _python_type_to_json_schema(type_str: str | None) -> dict[str, Any]:
    """Map a Python type annotation string to a JSON Schema snippet."""
    if not type_str:
        return {"type": "string"}

    raw = type_str.strip()
    parts = [part.strip() for part in raw.split("|")]
    non_none_parts = [part for part in parts if part != "None"]
    effective = non_none_parts[0] if non_none_parts else "string"

    if effective == "str":
        return {"type": "string"}
    if effective == "int":
        return {"type": "integer"}
    if effective == "float":
        return {"type": "number"}
    if effective == "bool":
        return {"type": "boolean"}
    if effective.startswith("list[") and effective.endswith("]"):
        inner = effective[5:-1].strip()
        inner_schema = _python_type_to_json_schema(inner)
        return {"type": "array", "items": inner_schema}
    if effective == "list":
        return {"type": "array"}
    if effective == "dict" or effective.startswith("dict["):
        return {"type": "object"}
    return {"type": "string"}


def _split_docstring(docstring: str | None) -> tuple[str, dict[str, str]]:
    """Split a docstring into a tool description and per-argument descriptions."""
    if not docstring:
        return "", {}

    arg_descriptions: dict[str, str] = {}
    lines = docstring.strip().splitlines()
    body_lines: list[str] = []

    for line in lines:
        match = ARG_DOCSTRING_PATTERN.match(line)
        if match:
            arg_name = match.group(1)
            desc = match.group(2) or ""
            arg_descriptions[arg_name] = desc.strip()
        else:
            body_lines.append(line)

    cleaned_description = "\n".join(body_lines).strip()
    return cleaned_description, arg_descriptions


def _host_docstring(name: str, docstring: str) -> str:
    """Rewrite pod-specific tool documentation for direct host execution."""
    replacements = (
        ("the pod", "the host workspace"),
        ("inside the pod", "on the host"),
        ("in the pod", "on the host"),
        ("outside the pod", "outside the host workspace"),
        ("pod filesystem", "host filesystem"),
        ("pod path", "host path"),
        ("pod-side", "host-side"),
        ("Environment", "host workspace"),
        ("/workspace/", "launch directory/"),
        ("/workspace", "launch directory"),
        ("/tool_outputs/", ".syna/tool_outputs/"),
        ("/user_messages/", ".syna/user_messages/"),
    )
    transformed = docstring
    for old, new in replacements:
        transformed = transformed.replace(old, new)
    transformed = re.sub(
        r"\benvironment\b", "host workspace", transformed, flags=re.IGNORECASE
    )
    if name == "execute_command":
        transformed = transformed.replace(
            "Run a command in the host workspace (behavior described under host workspace).",
            "Run a command directly on the host using its native shell. Commands start in the launch directory.",
        )
        transformed = transformed.replace(
            "a full bash command line",
            "a full command line in the host's native shell",
        )
        if host_shell_is_legacy_powershell():
            transformed = transformed.replace(
                "Pipes, redirection, `&&`, and quoting work.",
                "Pipes, redirection, and quoting work; chain steps with `;`"
                " (this host's shell does not support `&&`).",
            )
        transformed = transformed.replace(
            "To create a file, use a quoted heredoc so the shell expands nothing:"
            " `cat > launch directory/report/build.py <<'EOF'` … `EOF`.",
            "Create files with the host's native tools or the file tools.",
        )
        transformed = transformed.replace(
            "Create new files with `edit_file`'s create operation; on the host,"
            " a quoted heredoc also works so the shell expands nothing:"
            " `cat > launch directory/report/build.py <<'EOF'` … `EOF`.",
            "Create new files with `edit_file`'s create operation or the"
            " host's native tools.",
        )
        transformed = transformed.replace(
            'Example: execute_command(command="cd launch directory/app && python3 -m pytest -q 2>&1 | tail -n 30")',
            'Example: execute_command(command="python -m pytest -q")',
        )
    elif name == "process":
        transformed = transformed.replace(
            "the bash command to run",
            "the command to run in the host's native shell",
        )
    elif name == "subagent":
        transformed = transformed.replace(
            "its transcript and any response stay in"
            " launch directory/subagents/{name}/.",
            "its transcript and any response stay under the session's"
            " `.syna` directory; use the paths returned by spawn and check.",
        )
    elif name == "browser":
        transformed = transformed.replace(
            "it does not have access to the host workspace's filesystem",
            "it does not have access to your files",
        )
    elif name in {
        "read_file",
        "edit_file",
        "inspect_image",
        "speech_to_text",
        "text_to_speech",
        "share_file",
    }:
        transformed = transformed.replace(
            "absolute path.",
            "host path; relative paths start in the launch directory.",
        )
        transformed = transformed.replace(
            "absolute path to an image file on the host workspace.",
            "host path to an image file; relative paths start in the launch directory.",
        )
        transformed = transformed.replace(
            "absolute path to an audio file on the host workspace",
            "host path to an audio file; relative paths start in the launch directory",
        )
        transformed = transformed.replace(
            "absolute path to a text file on the host workspace.",
            "host path to a text file; relative paths start in the launch directory.",
        )
        transformed = transformed.replace(
            "absolute path to an existing file or directory.",
            "host path to an existing file or directory.",
        )
        transformed = transformed.replace(
            'Example: read_file(file_path="launch directory/app/main.py", start=1, limit=80)',
            'Example: read_file(file_path="src/main.py", start=1, limit=80)',
        )
        transformed = transformed.replace(
            '{"file_path": "launch directory/app.py", "operations":',
            '{"file_path": "src/app.py", "operations":',
        )
    transformed = re.sub(r"\bpod\b", "host workspace", transformed, flags=re.IGNORECASE)
    return transformed


def function_metadata_to_tool_schema(
    metadata: dict[str, Any], unleashed: bool = False
) -> dict[str, Any]:
    """Convert one function metadata entry to an OpenRouter function tool spec."""
    name = metadata["name"]
    docstring = metadata.get("docstring") or ""
    if unleashed:
        docstring = _host_docstring(name, docstring)
    tool_description, arg_descriptions = _split_docstring(docstring)

    properties: dict[str, Any] = {}
    required: list[str] = []

    for arg in metadata.get("arguments", []):
        arg_name = arg["name"]
        if arg_name.startswith("*"):
            continue

        prop_schema = _python_type_to_json_schema(arg.get("type"))
        override = ARGUMENT_SCHEMA_OVERRIDES.get((name, arg_name))
        if override is not None:
            prop_schema = dict(override)
        desc = arg_descriptions.get(arg_name)
        if desc:
            prop_schema["description"] = desc

        properties[arg_name] = prop_schema

        type_str = arg.get("type") or ""
        is_optional = "None" in [p.strip() for p in type_str.split("|")]
        if not arg.get("has_default") and not is_optional:
            required.append(arg_name)

    return {
        "type": "function",
        "function": {
            "name": name,
            "description": tool_description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


def get_tool_definitions(
    tools_path=None, unleashed: bool = False
) -> list[dict[str, Any]]:
    """Return OpenRouter-compatible tool schemas for all tools in tools.py."""
    if tools_path is None:
        from ..capabilities import tools

        tools_path = tools.__file__

    metadata_list = get_function_metadata(tools_path)
    from ..capabilities.tools import TOOL_REGISTRY

    allowed_names = set(TOOL_REGISTRY.keys())

    schemas = []
    for metadata in metadata_list:
        if metadata["name"] in allowed_names:
            schemas.append(
                function_metadata_to_tool_schema(metadata, unleashed=unleashed)
            )
    return schemas
