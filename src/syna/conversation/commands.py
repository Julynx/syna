"""User slash commands for the CLI, executed locally on the host."""

import shlex
import shutil
import sys
import tkinter as tk
from pathlib import Path, PurePath
from tkinter import filedialog

from bollard import Container

from ..pod_io import pod_copy_from, pod_copy_to
from ..state import get_container
from ..runtime import is_unleashed, resolve_workspace_path


def send(dest_path, session=None):
    src_path = _select_file_or_folder()
    if src_path is None:
        return "No input file or folder selected"

    if is_unleashed():
        destination = resolve_workspace_path(dest_path)
        destination.mkdir(parents=True, exist_ok=True)
        source = Path(src_path)
        target = destination / source.name
        if source.is_dir():
            shutil.copytree(source, target, dirs_exist_ok=True)
        else:
            shutil.copy2(source, target)
        copied_path = str(target)
    else:
        container: Container = get_container()
        pod_copy_to(container, src_path, dest_path)
        copied_path = f"{dest_path.rstrip('/')}/{PurePath(src_path).name}"
    if session is not None:
        name = PurePath(src_path).name
        session.notify_file_upload(name, copied_path)
    if is_unleashed():
        return f"Copied '{src_path}' to '{copied_path}'"
    return f"Directory '{src_path}' copied from machine to '{dest_path}'"


def receive(src_path, session=None):
    dest_path = _select_folder()
    if dest_path is None:
        return "No output folder selected"

    if is_unleashed():
        source = resolve_workspace_path(src_path)
        destination = Path(dest_path) / source.name
        if source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True)
        else:
            shutil.copy2(source, destination)
    else:
        container: Container = get_container()
        pod_copy_from(container, src_path, dest_path)
        destination = Path(dest_path)
    if is_unleashed():
        return f"Copied '{src_path}' to '{destination}'"
    return f"Directory '{src_path}' copied from pod to '{dest_path}'"


def bye(session=None):
    sys.exit(0)


def show_help(session=None):
    return get_command_help()


def parse_and_execute_command(command_str: str, session=None) -> str:
    command = shlex.split(command_str.strip())

    error_msg_unreg = f"Unregistered command {command_str}"
    try:
        command_name = command[0].strip().removeprefix("/")
    except IndexError as index_error:
        raise ValueError(error_msg_unreg) from index_error
    if command_name not in registered_commands:
        raise ValueError(error_msg_unreg)
    reg_cmd = registered_commands[command_name]

    reg_cmd_n_args = reg_cmd["n_args"]
    reg_cmd_arg_help = reg_cmd["arg_help"]
    error_msg_n_args = (
        "Not enough arguments."
        f" Command {command_str} takes {reg_cmd_n_args} argument(s): {reg_cmd_arg_help}"
    )
    if len(command) - 1 != reg_cmd_n_args:
        raise ValueError(error_msg_n_args)

    args = command[1:]
    try:
        result = reg_cmd["callback"](*args, session=session)
    except Exception as exc:
        raise ValueError(f"Error invoking callback '{command_str}': {exc}") from exc
    return result


def get_command_help():
    lines = ["The following commands are supported:"]
    for command, params in registered_commands.items():
        description = params["description"]
        argument_help = params["arg_help"]
        if is_unleashed() and command == "send-to":
            description = "Select a file or folder to copy into the host workspace."
            argument_help = " 'dest_path' (Destination folder in the host workspace)"
        elif is_unleashed() and command == "get-from":
            description = "Copy a file or folder from the host workspace."
            argument_help = " 'src_path' (File or folder to copy)"
        cmd_text = f"\n  {description}\n    /{command}{argument_help}"
        lines.append(cmd_text)
    return "\n".join(lines)


def _select_folder():
    root = tk.Tk()
    root.withdraw()
    file_path = filedialog.askdirectory()
    return file_path


def _select_file_or_folder() -> str | None:
    result = {"path": None}

    def select_file():
        path = filedialog.askopenfilename(title="Select a file", parent=root)
        if path:
            result["path"] = path
            root.destroy()

    def select_folder():
        path = filedialog.askdirectory(title="Select a folder", parent=root)
        if path:
            result["path"] = path
            root.destroy()

    root = tk.Tk()
    root.title("Select File or Folder")

    tk.Button(
        root,
        text="Select File",
        command=select_file,
        width=20,
    ).pack(padx=20, pady=10)
    tk.Button(
        root,
        text="Select Folder",
        command=select_folder,
        width=20,
    ).pack(padx=20, pady=(0, 20))

    root.mainloop()

    return result["path"]


registered_commands = {
    "send-to": {
        "description": "Select a file or folder to send to Syna's pod.",
        "arg_help": " 'dest_path' (Folder in Syna's pod to send it to)",
        "n_args": 1,
        "callback": send,
    },
    "get-from": {
        "description": "Get a file or folder from Syna's pod.",
        "arg_help": " 'src_path' (File or folder to take from Syna's pod)",
        "n_args": 1,
        "callback": receive,
    },
    "help": {
        "description": "Show this help message.",
        "arg_help": "",
        "n_args": 0,
        "callback": show_help,
    },
    "exit": {
        "description": "End the chat with Syna.",
        "arg_help": "",
        "n_args": 0,
        "callback": bye,
    },
}
