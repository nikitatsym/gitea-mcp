"""The logs of CI: from the bytes that Gitea serves to the lines that the caller asks for."""

import io
import re
import zipfile
import zlib
from collections.abc import Iterator, Mapping
from typing import Any

from mcp_plinth import ToolError

_MAX_UNPACKED = 20 * 2**20


def compile_filter(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.PatternError as exc:
        raise ToolError(f"filter: not a regular expression: {exc}") from exc


def asked_lines(log: bytes, values: Mapping[str, Any]) -> str:
    """The lines that match `filter`, and of them the last `tail`."""
    # Gitea cuts a line at 64 KiB, even inside a letter (modules/actions/log.go).
    lines = log.decode(errors="replace").splitlines()
    if "filter" in values:
        pattern = compile_filter(values["filter"])
        lines = [line for line in lines if pattern.search(line)]
    return "\n".join(lines[-values["tail"] :])  # -0 is the start, so 0 takes all lines


def unpack(archive: bytes, where: str) -> Iterator[tuple[str, bytes]]:
    """The name and the content of every log in the archive of a run.

    They are read one by one, not by name: Gitea can pack two under the same name.
    """
    try:
        packed = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"{where}: the log archive is not a readable zip: {exc}") from exc
    left = _MAX_UNPACKED
    with packed:
        for info in packed.infolist():
            try:
                with packed.open(info) as file:
                    log = file.read(left + 1)
            except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
                raise ValueError(f"{where}: log file {info.filename!r}: {exc}") from exc
            left -= len(log)
            if left < 0:
                raise ToolError(
                    f"{where}: the unpacked logs have more than {_MAX_UNPACKED} bytes; "
                    "read the jobs one by one with DownloadActionsRunJobLogs"
                )
            yield info.filename, log
