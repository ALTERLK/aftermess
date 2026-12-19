"""Recognize printed Python failures without treating ordinary error prompts as failures."""

import re

_HEADER = re.compile(r"(?m)^Traceback \(most recent call last\):?[ \t]*\r?$")
_TERMINAL = re.compile(
    r"(?:[a-zA-Z_]\w*\.)*(?:[A-Z]\w*(?:Error|Exception)|Exception|KeyboardInterrupt|SystemExit)"
    r":\s*\S.*"
)


def printed_failure(text: str) -> bool:
    """Look for a real traceback header or a final, unindented exception line."""
    if not isinstance(text, str) or not text:
        return False
    if _HEADER.search(text):
        return True
    head, _, last = text.rstrip().rpartition("\n")
    if not _TERMINAL.fullmatch(last):
        return False
    # Example output and explicitly handled failures can include a literal type name.
    return not re.search(
        r"(?i)\b(?:example|expected|handled)(?: (?:output|error|exception))?:\s*$",
        head,
    )


def printed_exception(text: str) -> tuple[str, str] | None:
    """Read the final traceback's exception, even when cleanup prints more lines."""
    if not printed_failure(text):
        return None
    parts = _HEADER.split(text)
    lines = parts[-1].splitlines() if len(parts) > 1 else [text.rstrip().rpartition("\n")[2]]
    for line in lines:
        if _TERMINAL.fullmatch(line):
            kind, _, message = line.partition(":")
            return kind, message.strip()
    return None
