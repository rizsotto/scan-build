# SPDX-License-Identifier: MIT
"""This module is responsible for parsing compilation database entries."""

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clanganalyzer import shell_split

__all__ = ["Compilation", "CompilationDatabase", "classify_source"]


@dataclass(frozen=True)
class CompilationEntry:
    """Represents a compilation database entry.

    Attributes:
        directory: Working directory for the compilation
        file: Source file path (relative to directory)
        arguments: List of compiler arguments
    """

    directory: str
    file: str
    arguments: list[str]

    @classmethod
    def from_db_entry(cls, entry: dict[str, Any]) -> "CompilationEntry":
        """Create CompilationEntry from compilation database entry."""
        directory = entry["directory"]
        file = entry["file"]

        # Handle both "arguments" (list) and "command" (string) formats,
        # prefer "arguments" as the specification says
        if "arguments" in entry:
            arguments = entry["arguments"]
            if not isinstance(arguments, list):
                arguments = [arguments]
        elif os.name == "nt":
            arguments = _split_windows(entry["command"])
        else:
            arguments = shell_split(entry["command"])

        return cls(directory=directory, file=file, arguments=arguments)


@dataclass
class Compilation:
    """Represents a compilation of a single source file."""

    directory: str
    source: str
    compiler: str
    flags: list[str]

    @classmethod
    def from_entry(cls, entry: CompilationEntry) -> "Compilation":
        """Create compilation from a compilation database entry."""
        directory = os.path.normpath(entry.directory)
        source = entry.file if os.path.isabs(entry.file) else os.path.join(directory, entry.file)
        source = os.path.normpath(source)

        # Extract compiler and flags from arguments
        compiler, flags = cls._parse_arguments(entry.arguments)

        return cls(directory=directory, source=source, compiler=compiler, flags=flags)

    @staticmethod
    def _parse_arguments(arguments: list[str]) -> tuple[str, list[str]]:
        """Parse compiler arguments to extract compiler type and flags.

        Returns:
            Tuple of (compiler_type, flags) where compiler_type is "c" or "c++"
        """
        if not arguments:
            return "c", []

        # Determine compiler type from executable name
        executable = os.path.basename(arguments[0])
        is_cxx = any(pattern in executable for pattern in ["c++", "cxx", "g++", "clang++"])
        compiler_type = "c++" if is_cxx else "c"

        # Return all arguments except the compiler executable as flags
        # The analyzer will reconstruct the command as needed
        return compiler_type, arguments[1:]

    def as_dict(self) -> dict[str, Any]:
        """Convert compilation to dictionary representation."""
        return {
            "source": self.source,
            "directory": self.directory,
            "compiler": self.compiler,
            "flags": self.flags,
        }


class CompilationDatabase:
    """Compilation database loader."""

    @staticmethod
    def load(filename: str) -> Iterable[Compilation]:
        """Load compilations from compilation database file.

        :param filename: Path to compilation database JSON file
        :returns: Iterator of Compilation objects
        """
        with open(filename, encoding="utf-8") as handle:
            entries = json.load(handle)

        for entry_data in entries:
            entry = CompilationEntry.from_db_entry(entry_data)
            yield Compilation.from_entry(entry)

    @staticmethod
    def file_commonprefix(filename: str) -> Path | None:
        """Create file prefix from a compilation database entries."""
        with open(filename, encoding="utf-8") as handle:
            return _commonprefix(os.path.normpath(os.path.join(item["directory"], item["file"])) for item in json.load(handle))


def _commonprefix(files: Iterable[str]) -> Path | None:
    """Find the common directory of the given files.

    :param files: list of file names.
    :return: the longest common directory of all files, or None if no common directory."""
    directories = [os.path.dirname(file) for file in files]
    if not directories:
        return None
    try:
        return Path(os.path.commonpath(directories))
    except ValueError:
        # mix of absolute and relative paths, or different drives
        return None


def _split_windows(string: str) -> list[str]:
    """Split a command string into arguments by the Windows rules.

    Follows CommandLineToArgvW, as clang does on Windows: backslashes are
    literal unless followed by a quote, 2n backslashes and a quote give n
    backslashes and the quote toggles quoting, 2n+1 backslashes and a quote
    give n backslashes and a literal quote. Two quotes inside quotes give a
    literal quote."""
    result: list[str] = []
    current: list[str] = []
    in_token = False
    quoted = False
    index = 0
    while index < len(string):
        char = string[index]
        if char in " \t\r\n" and not quoted:
            if in_token:
                result.append("".join(current))
                current = []
                in_token = False
            index += 1
            continue
        in_token = True
        if char == "\\":
            end = index
            while end < len(string) and string[end] == "\\":
                end += 1
            count = end - index
            if end < len(string) and string[end] == '"':
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')
                    end += 1
            else:
                current.append("\\" * count)
            index = end
        elif char == '"':
            if quoted and string[index + 1 : index + 2] == '"':
                current.append('"')
                index += 1
            else:
                quoted = not quoted
            index += 1
        else:
            current.append(char)
            index += 1
    if in_token:
        result.append("".join(current))
    return result


def classify_source(filename: str, c_compiler: bool = True) -> str | None:
    """Classify source file names and returns the presumed language,
    based on the file name extension.

    :param filename:    the source file name
    :param c_compiler:  indicate that the compiler is a C compiler,
    :return: the language from file name extension."""

    mapping = {
        ".c": "c" if c_compiler else "c++",
        ".i": "c-cpp-output" if c_compiler else "c++-cpp-output",
        ".ii": "c++-cpp-output",
        ".m": "objective-c",
        ".mi": "objective-c-cpp-output",
        ".mm": "objective-c++",
        ".mii": "objective-c++-cpp-output",
        ".C": "c++",
        ".cc": "c++",
        ".CC": "c++",
        ".cp": "c++",
        ".cpp": "c++",
        ".cxx": "c++",
        ".c++": "c++",
        ".C++": "c++",
        ".txx": "c++",
    }

    __, extension = os.path.splitext(os.path.basename(filename))
    return mapping.get(extension)
