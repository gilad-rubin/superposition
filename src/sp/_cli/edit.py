"""``sp edit``: change one sentence of a text document, or open ``$EDITOR``.

No patch language, in either direction. Both paths read the current text,
rebuild the WHOLE ``{"text": ...}`` document client-side, and publish it
through the handle *this* invocation fetched — so a change that landed in
between is refused by the Gate's compare-and-swap (``StaleSubject``, exit 7)
rather than overwritten, and re-running the very same command against the
moved head is the entire repair: it either applies cleanly or refuses on zero
matches.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import sp
from sp._cli.main import (
    Console,
    Context,
    _address,
    _confirm,
    _diff_lines,
    _is_text_document,
    _published,
    _resolved,
)
from sp._cli.render import (
    EXIT_CONFLICT,
    EXIT_USAGE,
    NextCommand,
    Outcome,
    Refusal,
    command,
    usage,
)

# --------------------------------------------------------------------------
# What this argv asked for


def _replacement_request(
    args: argparse.Namespace, console: Console
) -> tuple[str | None, str]:
    """The named replacement, or ``(None, "")`` for the editor path.

    ``--find`` and ``--with``/``--with-stdin`` travel together: half a
    replacement is never a guess about the other half.

    ``--with-stdin`` drops one trailing newline, exactly as ``$(…)`` does, so
    ``--with "x"`` and a heredoc carrying ``x`` mean the same replacement.
    ``--find`` names a sentence, never the newline after it, so a heredoc's
    own terminator would otherwise split the paragraph every single time.
    """
    named = args.replacement is not None or args.with_stdin
    if args.find is None:
        if named:
            raise usage(
                "--with/--with-stdin needs --find: name the text it replaces",
                hint="drop both to edit the whole text in $EDITOR",
            )
        return None, ""
    if not named:
        raise usage(
            "--find needs --with or --with-stdin: name what takes its place",
            hint="drop both to edit the whole text in $EDITOR",
        )
    if not args.find:
        raise usage("--find needs the exact text to replace, not an empty string")
    if args.with_stdin:
        return args.find, console.stdin.read().removesuffix("\n")
    return args.find, str(args.replacement)


def _match_conflict(
    matches: int, *, find: str, address: str, resolved: str, pin: str
) -> Refusal:
    """Zero or many: the operator's sentence is not a place, so nothing moves."""
    hint = (
        "the text moved since you read it — re-read it and name a sentence "
        "that is still there"
        if matches == 0
        else "narrow --find until it names exactly one place"
    )
    return Refusal(
        "EditMatchConflict",
        f"--find matched {matches} times in {resolved}; edit replaces exactly "
        "one occurrence, so nothing was written",
        exit_code=EXIT_CONFLICT,
        fields={
            "matches": matches,
            "find": find,
            "address": address,
            "resolved": resolved,
            "pin": pin,
        },
        hint=hint,
        next=[
            NextCommand("read the current text", command(["get", address, "--text"]))
        ],
    )


# --------------------------------------------------------------------------
# The editor path


def _editor_argv(env: Mapping[str, str]) -> list[str]:
    """``$VISUAL``, then ``$EDITOR`` — split as a shell would, so flags survive."""
    for name in ("VISUAL", "EDITOR"):
        value = env.get(name, "").strip()
        if value:
            return shlex.split(value)
    raise usage(
        "no editor: set $VISUAL or $EDITOR",
        hint='or name the change: sp edit ADDRESS --find "old" --with "new" '
        "--reason ...",
    )


def _edited_in_editor(text: str, *, name: str, console: Console) -> str:
    """Hand the unwrapped text to the operator's editor and read it back.

    The buffer is a temp ``.txt`` that dies with this call — ``get --output``
    stays the only file ``sp`` leaves behind.
    """
    if console.machine:
        raise usage(
            "the editor flow needs a terminal; off one, name the change with "
            "--find and --with/--with-stdin",
            hint='sp edit ADDRESS --find "old" --with "new" --reason ... --yes',
        )
    argv = _editor_argv(console.env)
    with tempfile.TemporaryDirectory(prefix="sp-edit-") as directory:
        buffer = Path(directory) / f"{name}.txt"
        buffer.write_text(text, encoding="utf-8")
        finished = subprocess.run([*argv, str(buffer)], check=False)
        if finished.returncode != 0:
            raise usage(
                f"{argv[0]} exited {finished.returncode}; nothing was written"
            )
        return buffer.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# The verb


def edit(args: argparse.Namespace, context: Context) -> Outcome:
    console = context.console
    address = _address(args.address, console)
    find, replacement = _replacement_request(args, console)

    handle = context.session.instances.select(address)
    content = handle.content()
    resolved = _resolved(handle)
    if not _is_text_document(content):
        shape = (
            sorted(content) if isinstance(content, dict) else type(content).__name__
        )
        raise usage(
            f"edit changes documents shaped exactly {{'text': <str>}}; "
            f"{resolved} holds {shape}",
            hint="read it with `sp get` and replace the whole document with "
            "`sp publish --content`",
            next=[
                NextCommand("read the whole document", command(["get", address])),
            ],
        )
    text = str(content["text"])

    if find is None:
        edited = _edited_in_editor(text, name=handle.instance.name, console=console)
        replacements: int | None = None
        mode = "editor"
    else:
        matches = text.count(find)
        if matches != 1:
            raise _match_conflict(
                matches,
                find=find,
                address=address,
                resolved=resolved,
                pin=handle.pin,
            )
        edited = text.replace(find, replacement, 1)
        replacements = 1
        mode = "find"

    if mode == "editor" and edited == text:
        return Outcome(
            data={
                "mode": mode,
                "replacements": replacements,
                "changed": False,
                "address": handle.address,
                "resolved": resolved,
                "pin": handle.pin,
            },
            lines=[
                f"{resolved} came back from the editor unchanged; "
                "nothing was published"
            ],
        )

    proposed: dict[str, Any] = {"text": edited}
    diff = _diff_lines(content, proposed, address=resolved)

    if args.dry_run:
        return Outcome(
            data={
                "dry_run": True,
                "would": "publish",
                "mode": mode,
                "replacements": replacements,
                "address": handle.address,
                "resolved": resolved,
                "pin": handle.pin,
                "changed": bool(diff),
                "diff": diff,
            },
            lines=[
                *(diff or ["(no content change)"]),
                "",
                "dry run: nothing was published",
            ],
        )

    if not args.yes:
        _confirm_or_refuse(args, console, handle=handle, resolved=resolved, diff=diff)

    return _replaced(
        _published(handle, handle.publish(content=proposed, reason=args.reason)),
        mode=mode,
        replacements=replacements,
    )


def _confirm_or_refuse(
    args: argparse.Namespace,
    console: Console,
    *,
    handle: sp.InstanceHandle,
    resolved: str,
    diff: list[str],
) -> None:
    """Show what is about to change, and let a human stop it."""
    if console.machine:
        raise Refusal(
            "ConfirmationRequired",
            "edit needs confirmation; off a terminal that means --yes",
            exit_code=EXIT_USAGE,
            fields={"diff": diff},
            hint="review the diff, then re-run with --yes",
            next=[
                NextCommand(
                    "edit without the prompt", command([*console.argv, "--yes"])
                )
            ],
        )
    for line in diff or ["(no content change)"]:
        console.stdout.write(line + "\n")
    if args.with_stdin:
        # The replacement text WAS stdin; there is nobody left to answer.
        raise Refusal(
            "ConfirmationRequired",
            "--with-stdin read the replacement from stdin, so the prompt has "
            "no one to ask; pass --yes",
            exit_code=EXIT_USAGE,
            hint="the diff above is what --yes would publish",
            next=[
                NextCommand(
                    "edit without the prompt", command([*console.argv, "--yes"])
                )
            ],
        )
    question = f"publish to {handle.address} from {resolved}? [y/N] "
    if not _confirm(console, question):
        raise Refusal(
            "Aborted",
            "edit aborted at the confirmation prompt; nothing was written",
            exit_code=EXIT_USAGE,
        )


def _replaced(outcome: Outcome, *, mode: str, replacements: int | None) -> Outcome:
    """The published receipt, told as an edit: which path, how many places."""
    outcome.data["mode"] = mode
    outcome.data["replacements"] = replacements
    if replacements is not None:
        outcome.lines.append(f"({replacements} occurrence replaced)")
    return outcome
