#!/usr/bin/env python3
"""
makepaper.py

Build a paper from its LaTeX sources.

Run it inside a paper directory:

    makepaper.py                     build every paper in the directory
    makepaper.py --quick             one typesetting pass, no biber
    makepaper.py foo.body.tex        build only foo

Each paper foo is built from its wrapper, foo_paper.tex, into foo_paper.pdf.
The underscore marks where the paper's name ends and the wrapper's begins,
so a paper's name uses hyphens and never an underscore.

Building is the default command; "makepaper.py paper ..." says the same thing.

A build:

    1. localizes figures and inputs, and stops if any are missing;
       copies each figure's script and the data it reads into
       figures/localized-sources, and the shared JavaScript helpers into
       figures/javascript, so that anyone can remake the figures
    2. writes foo.bib, holding exactly what the paper cites
    3. writes single-line .txt versions of the title, logline,
       abstract, and acknowledgments
    4. typesets: lualatex, biber, lualatex, lualatex
    5. records pages, words, todos, and so on in the writing logs
    6. has Skim reload the PDF and bring it to the front

Some of these steps are also commands of their own:

    makepaper.py localize FILE.tex ...
    makepaper.py sources FILE.tex ...
    makepaper.py clean [--dry-run]
    makepaper.py localbib OUTPUT.bib FILE.tex ...
    makepaper.py singleline FILE.tex ...
    makepaper.py todos [--total] FILE.tex ...

Standard library only.
Written to run on Python 3.9 and later.
"""

import argparse
import datetime
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


########################################
## settings
########################################

## the master bibliography;
## if more files are listed, they are searched in order
## and the first file that holds a cited key wins
BIBLIOGRAPHY_FILES = [
    Path.home() / "papers" / "paperverse" / "paperverse.bib",
]

## one file per month of writing data goes here
CENTRAL_LOG_DIRECTORY = Path.home() / "papers" / "log" / "writing"

## per-paper progress logs go here, inside the paper directory
LOCAL_LOG_DIRECTORY = Path("log")

## parts of a paper that also get a single-line .txt version
SINGLE_LINE_PARTS = [
    "title",
    "logline",
    "abs",
    "acknowledgments",
]

## a wrapper is <paper><separator><wrapper name>.tex: foo_paper.tex
WRAPPER_SEPARATOR = "_"

## what each build target runs;
## the wrapper for a target is <paper>-<target>.tex
BUILD_TARGETS = {
    "paper": {
        "typesetting_command": ["lualatex", "-synctex=1"],
        "bibliography_command": ["biber"],
        "full_build_extra_passes": 2,
    },
}

## the command that runs when none is named
DEFAULT_COMMAND = "paper"

## AppleScript that has Skim reload a finished PDF, once,
## and bring it to the front; it is given the PDF's full path.
## Skim's own "Check for file changes" should be off, so that Skim
## never reads the PDF while LaTeX is still writing it.
SKIM_RELOAD_SCRIPT = """\
on run arguments
    set pdfFile to POSIX file (item 1 of arguments)
    set pdfPath to POSIX path of (pdfFile as alias)
    tell application "Skim"
        try
            set openDocuments to (get documents whose path is pdfPath)
            if (count of openDocuments) > 0 then revert openDocuments
        end try
        open pdfFile
        activate
    end tell
end run
"""

## used instead if the AppleScript cannot be run;
## the PDF's name is added at the end
PDF_VIEWER_FALLBACK_COMMAND = ["open", "-a", "Skim"]

FIGURES_DIRECTORY = Path("figures")
LOCALIZED_FIGURES_DIRECTORY = Path("figures") / "localized"
LOCALIZED_FIGURE_LINKS_DIRECTORY = Path("figures") / "localized-links"

LOCALIZED_INPUTS_DIRECTORY = Path("inputs") / "localized"
LOCALIZED_INPUT_LINKS_DIRECTORY = Path("inputs") / "localized-links"

## directories with this name are never searched
PRUNED_DIRECTORY_NAME = "archive"

## each localized figure's script and the data it reads are copied here,
## with a README.md and rebuild.zsh
LOCALIZE_FIGURE_SOURCES = True
FIGURE_SOURCES_DIRECTORY = Path("figures") / "localized-sources"

## the shared JavaScript helpers those scripts use are copied here
FIGURE_HELPERS_DIRECTORY = Path("figures") / "javascript"

## where figure scripts find the shared JavaScript helpers:
## require(join(homedir(), "javascript", ...))
JAVASCRIPT_HELPERS_DIRECTORY = Path.home() / "javascript"

## kinds of figure script looked for beside each figure
FIGURE_SCRIPT_SUFFIXES = [".js", ".m", ".py"]

## figure data larger than this is left out and reported;
## figure scripts should read compact figure data only
MAXIMUM_LOCALIZED_DATA_BYTES = 50 * 1024 * 1024


########################################
## patterns
########################################

LINE_END_COMMENT_PATTERN = re.compile(r"(?<!\\)%.*")

LOCALIZED_FIGURE_PATTERN = re.compile(r"\{figures/localized/(.*?)\}")

LOCALIZED_INPUT_PATTERN = re.compile(r"\{inputs/localized/(.*?)\}")

TEXT_FILE_SUFFIX_PATTERN = re.compile(r"\.t..$")

## figure scripts: fig<name>NNN
SCRIPT_VERSION_PATTERN = re.compile(r"^(.*?)(\d{3,})$")

## a header comment line in JavaScript, MATLAB, Python, or zsh
SCRIPT_COMMENT_PATTERN = re.compile(r"^\s*(?:////|//|%%|%|##|#)\s?(.*)$")

## Key: value, as in "Reads:   ../data/foo.json"
SCRIPT_HEADER_KEY_PATTERN = re.compile(r"^\s*([A-Za-z][A-Za-z ]*?):\s*(.*)$")

## a relative path: ./x or ../x
SCRIPT_INPUT_PATH_PATTERN = re.compile(r"\.\.?/[\w./-]+")

## join(here, "..", "data", "foo.json") or join(__dirname, ...)
SCRIPT_JOIN_PATTERN = re.compile(r'join\(\s*(?:here|__dirname)\s*,\s*((?:"[^"]*"\s*,?\s*)+)\)')

## MATLAB: load('../data/foo.mat')
SCRIPT_LOAD_PATTERN = re.compile(r"""\bload\(\s*['"]([^'"]+)['"]""")

## require(join(homedir(), "javascript", "general", "foo.js"))
HELPER_REQUIRE_PATTERN = re.compile(r'homedir\(\)\s*,\s*"javascript"\s*,\s*((?:"[^"]*"\s*,?\s*)+)\)')

## the part of such a path that a localized copy rewrites
HELPER_ROOT_PATTERN = re.compile(r'(?:require\("node:os"\)\.)?homedir\(\)\s*,\s*"javascript"')

## require("./foo.js") within the helpers
RELATIVE_REQUIRE_PATTERN = re.compile(r'require\(\s*"(\.{1,2}/[^"]+)"\s*\)')

## \cite, \citep, \citet, \textcite, \parencite, \autocite, \nocite, ...
## with any optional arguments
CITATION_PATTERN = re.compile(
    r"\\[A-Za-z]*[Cc]ite[A-Za-z]*\*?\s*(?:\[[^\]]*\]\s*)*\{([^{}]*)\}"
)

BIBLIOGRAPHY_ENTRY_HEAD_PATTERN = re.compile(
    r"\s*([A-Za-z]+)\s*\{\s*([^,\s{}]+)\s*,"
)

BIBLIOGRAPHY_ALIASES_PATTERN = re.compile(
    r"^\s*ids\s*=\s*\{([^{}]*)\}",
    re.MULTILINE | re.IGNORECASE,
)

BIBLIOGRAPHY_PARENT_PATTERN = re.compile(
    r"^\s*(?:crossref|xref|xdata)\s*=\s*\{([^{}]*)\}",
    re.MULTILINE | re.IGNORECASE,
)

TODO_PATTERN = re.compile(r"\\todo\{")

OUTPUT_WRITTEN_PATTERN = re.compile(r"\((\d+) pages?, (\d+) bytes\)")

MISSING_CITATION_PATTERN = re.compile(
    r"didn't find a database entry for\s+['\"`]?([^'\"`\s]+?)['\"`]?(?:\s|$)"
)

## removed when making the single-line version of a file
SINGLE_LINE_REMOVAL_PATTERNS = [
    re.compile(r"\\begin\{textblock\}"),
    re.compile(r"\\end\{textblock\}"),
    re.compile(r"\\item(?![A-Za-z])"),
    re.compile(r"\\bigskip(?![A-Za-z])"),
    re.compile(r"\\medskip(?![A-Za-z])"),
    re.compile(r"\\smallskip(?![A-Za-z])"),
    re.compile(r"\\\\"),
]


########################################
## small tools
########################################

def say(message):
    """Print a message straight away, so it stays in order with LaTeX's output."""
    print(message, flush=True)


def warn(message):
    """Print a warning on standard error."""
    print("makepaper: " + message, file=sys.stderr, flush=True)


def read_text(path):
    """Read a text file, keeping any odd bytes intact."""
    return Path(path).read_text(encoding="utf-8", errors="surrogateescape")


def write_text(path, text):
    """Write a text file with Unix line endings."""
    with open(
        path,
        "w",
        encoding="utf-8",
        errors="surrogateescape",
        newline="\n",
    ) as handle:
        handle.write(text)


def write_text_if_changed(path, text):
    """Write a text file only when its content would change."""
    path = Path(path)
    if path.is_file():
        if read_text(path) == text:
            return False
    write_text(path, text)
    return True


def remove_latex_comments(text):
    """Drop comment lines whole, and line-end comments from other lines."""
    kept_lines = []
    for line in text.split("\n"):
        if line.lstrip().startswith("%"):
            continue
        kept_lines.append(LINE_END_COMMENT_PATTERN.sub("", line))
    return "\n".join(kept_lines)


def existing_files(paths):
    """Keep only the paths that are files, in the order given."""
    kept_paths = []
    for path in paths:
        if Path(path).is_file():
            kept_paths.append(Path(path))
    return kept_paths


def paper_part_files(paper_name):
    """All the parts of a paper: <paper>.*.tex, sorted by name."""
    part_files = []
    for candidate in sorted(Path(".").glob("*.tex")):
        if not candidate.name.startswith(paper_name + "."):
            continue
        if candidate.name == paper_name + ".tex":
            continue
        part_files.append(candidate)
    return part_files


########################################
## localizing figures and inputs
########################################

## every file and link that localizing makes or confirms is noted here,
## so that "makepaper.py clean" can remove whatever is no longer wanted
kept_localized_paths = set()


def keep(path):
    kept_localized_paths.add(os.path.normpath(str(path)))

def collect_localized_names(tex_files, pattern, lines_must_contain=None):
    """
    Names referred to as {figures/localized/NAME} or {inputs/localized/NAME}.
    Returns the names in order of first appearance, and for each name
    the places that refer to it, as (file, line number).
    """
    names = []
    places_by_name = {}
    for tex_file in existing_files(tex_files):
        line_number = 0
        for line in read_text(tex_file).split("\n"):
            line_number = line_number + 1
            if line.lstrip().startswith("%"):
                continue
            line = LINE_END_COMMENT_PATTERN.sub("", line)
            if lines_must_contain is not None:
                if lines_must_contain not in line:
                    continue
            for match in pattern.finditer(line):
                name = match.group(1)
                ## names built from commands cannot be found; include those by hand
                if "\\" in name:
                    continue
                if name not in names:
                    names.append(name)
                    places_by_name[name] = []
                place = (str(tex_file), line_number)
                if place not in places_by_name[name]:
                    places_by_name[name].append(place)
    return names, places_by_name


def announce_missing(kind, missing_names, places_by_name, searched):
    """Print the missing figures or inputs so that they cannot be overlooked."""
    rule = "=" * 60
    say("")
    say(rule)
    say("MISSING " + kind.upper() + ": " + str(len(missing_names)))
    say(rule)
    for missing_name in missing_names:
        say("")
        say("  " + missing_name)
        for file_name, line_number in places_by_name.get(missing_name, []):
            say("      wanted by " + file_name + ", line " + str(line_number))
    say("")
    say("Searched " + searched + ", skipping any directory named " + PRUNED_DIRECTORY_NAME + ".")
    say(rule)
    say("")


def index_files_by_name(search_root, excluded_directories):
    """
    Walk a tree once, following symbolic links, and map each
    file name to every path that carries it, in a fixed order.
    """
    excluded_strings = []
    for excluded_directory in excluded_directories:
        excluded_strings.append(str(excluded_directory))

    paths_by_name = {}
    visited_directories = set()

    for directory, subdirectory_names, file_names in os.walk(
        search_root,
        followlinks=True,
    ):
        real_directory = os.path.realpath(directory)
        if real_directory in visited_directories:
            ## a loop of symbolic links; go no deeper
            subdirectory_names[:] = []
            continue
        visited_directories.add(real_directory)

        relative_directory = os.path.normpath(directory)

        kept_subdirectory_names = []
        for subdirectory_name in sorted(subdirectory_names):
            if subdirectory_name == PRUNED_DIRECTORY_NAME:
                continue
            subdirectory = os.path.normpath(
                os.path.join(relative_directory, subdirectory_name)
            )
            if subdirectory in excluded_strings:
                continue
            kept_subdirectory_names.append(subdirectory_name)
        subdirectory_names[:] = kept_subdirectory_names

        for file_name in sorted(file_names):
            file_path = os.path.normpath(
                os.path.join(relative_directory, file_name)
            )
            is_excluded = False
            for excluded_string in excluded_strings:
                if excluded_string in file_path:
                    is_excluded = True
            if is_excluded:
                continue
            if file_name not in paths_by_name:
                paths_by_name[file_name] = []
            paths_by_name[file_name].append(file_path)

    return paths_by_name


def copy_if_changed(source_path, destination_path):
    """Copy a file, following links, unless the copy is already up to date."""
    source_status = os.stat(source_path)
    if os.path.isfile(destination_path) and not os.path.islink(destination_path):
        destination_status = os.stat(destination_path)
        same_size = source_status.st_size == destination_status.st_size
        same_time = source_status.st_mtime_ns == destination_status.st_mtime_ns
        if same_size and same_time:
            return False
    if os.path.lexists(destination_path):
        os.remove(destination_path)
    shutil.copy2(source_path, destination_path)
    return True


def localize_names(
    names,
    search_root,
    localized_directory,
    links_directory,
    kind,
):
    """
    For each name: link the first match in the search tree into the
    links directory, then copy it into the localized directory.
    Returns the names that could not be found.
    """
    missing_names = []
    paths_by_name = None

    for name in names:
        link_path = links_directory / name
        localized_path = localized_directory / name

        ## os.path.exists follows the link, so a broken link counts as absent
        if os.path.exists(link_path):
            say(name + " already linked ...")
            localized_path.parent.mkdir(parents=True, exist_ok=True)
            copy_if_changed(link_path, localized_path)
            keep(link_path)
            keep(localized_path)
            continue

        say("finding " + name + " ...")

        if paths_by_name is None:
            paths_by_name = index_files_by_name(
                search_root,
                [
                    localized_directory,
                    links_directory,
                    FIGURE_SOURCES_DIRECTORY,
                    FIGURE_HELPERS_DIRECTORY,
                ],
            )

        candidate_paths = paths_by_name.get(Path(name).name, [])

        if len(candidate_paths) == 0:
            say("did not find " + name)
            missing_names.append(name)
            continue

        found_path = candidate_paths[0]

        distinct_real_paths = set()
        for candidate_path in candidate_paths:
            distinct_real_paths.add(os.path.realpath(candidate_path))
        if len(distinct_real_paths) > 1:
            say(
                "note: "
                + str(len(distinct_real_paths))
                + " different files are named "
                + Path(name).name
                + "; using "
                + found_path
            )

        link_path.parent.mkdir(parents=True, exist_ok=True)
        localized_path.parent.mkdir(parents=True, exist_ok=True)

        if os.path.lexists(link_path):
            os.remove(link_path)
        ## the link climbs back to the paper directory, then follows the
        ## found path down: ../../figures/somewhere/NAME
        steps_up = [".."] * len(link_path.parent.parts)
        link_target = os.path.join(*steps_up, found_path)
        os.symlink(link_target, link_path)

        copy_if_changed(link_path, localized_path)
        keep(link_path)
        keep(localized_path)
        say("found " + found_path + " ...")

    return missing_names


def localize(tex_files):
    """
    Localize the figures and text inputs that the given files refer to.

    Figures: every {figures/localized/NAME} is found in the figures tree,
    linked into figures/localized-links, and copied into figures/localized.

    Inputs: every \\input{inputs/localized/NAME} is found anywhere under
    the paper directory, linked into inputs/localized-links, and copied
    into inputs/localized.

    Returns the missing figures and the missing inputs.
    """
    LOCALIZED_FIGURES_DIRECTORY.mkdir(parents=True, exist_ok=True)
    LOCALIZED_FIGURE_LINKS_DIRECTORY.mkdir(parents=True, exist_ok=True)
    LOCALIZED_INPUTS_DIRECTORY.mkdir(parents=True, exist_ok=True)
    LOCALIZED_INPUT_LINKS_DIRECTORY.mkdir(parents=True, exist_ok=True)

    figure_names, figure_places = collect_localized_names(
        tex_files,
        LOCALIZED_FIGURE_PATTERN,
    )
    missing_figures = localize_names(
        figure_names,
        FIGURES_DIRECTORY,
        LOCALIZED_FIGURES_DIRECTORY,
        LOCALIZED_FIGURE_LINKS_DIRECTORY,
        "figures",
    )

    ## the figures' scripts and data; a problem here never stops a build
    if LOCALIZE_FIGURE_SOURCES:
        try:
            localize_figure_sources(figure_names)
        except Exception as error:
            warn("could not localize figure sources: " + str(error))

    raw_input_names, raw_input_places = collect_localized_names(
        tex_files,
        LOCALIZED_INPUT_PATTERN,
        lines_must_contain="\\input",
    )
    input_names = []
    input_places = {}
    for raw_input_name in raw_input_names:
        input_name = raw_input_name
        ## best if .tex or .txt is given in full; .tex is added if not
        if TEXT_FILE_SUFFIX_PATTERN.search(input_name) is None:
            input_name = input_name + ".tex"
        if input_name not in input_names:
            input_names.append(input_name)
            input_places[input_name] = []
        for place in raw_input_places[raw_input_name]:
            if place not in input_places[input_name]:
                input_places[input_name].append(place)

    missing_inputs = localize_names(
        input_names,
        Path("."),
        LOCALIZED_INPUTS_DIRECTORY,
        LOCALIZED_INPUT_LINKS_DIRECTORY,
        "inputs",
    )

    if len(missing_figures) > 0:
        announce_missing(
            "figures",
            missing_figures,
            figure_places,
            "the " + str(FIGURES_DIRECTORY) + " tree",
        )

    if len(missing_inputs) > 0:
        announce_missing(
            "inputs",
            missing_inputs,
            input_places,
            "the whole paper directory",
        )

    return missing_figures, missing_inputs


########################################
## localizing figure sources
########################################

def find_figure_script(figure_path):
    """
    The script that made a figure, looked for beside the figure itself.

    First choice: a script whose name the figure's name starts with,
        figfoo100.js  ->  figfoo100.pdf, figfoo100_09.pdf
    Second choice: a script whose name, less its version number, the
    figure's name starts with, and whose version number appears later
    in the figure's name,
        figfoo002.js  ->  figfoo_traits002.pdf
    Longer names win. Returns None when no script fits.
    """
    figure_stem = figure_path.stem
    directory = figure_path.parent

    script_paths = []
    for suffix in FIGURE_SCRIPT_SUFFIXES:
        for script_path in sorted(directory.glob("fig*" + suffix)):
            if script_path.is_file():
                script_paths.append(script_path)

    best_path = None
    best_length = 0
    for script_path in script_paths:
        script_stem = script_path.stem
        if figure_stem == script_stem:
            return script_path
        if figure_stem.startswith(script_stem):
            next_character = figure_stem[len(script_stem)]
            if next_character in "_-.":
                if len(script_stem) > best_length:
                    best_path = script_path
                    best_length = len(script_stem)
    if best_path is not None:
        return best_path

    for script_path in script_paths:
        version_match = SCRIPT_VERSION_PATTERN.match(script_path.stem)
        if version_match is None:
            continue
        script_base = version_match.group(1)
        script_version = version_match.group(2)
        if not figure_stem.startswith(script_base):
            continue
        remainder = figure_stem[len(script_base):]
        version_pattern = re.compile(r"(?<!\d)" + script_version + r"(?!\d)")
        if version_pattern.search(remainder) is None:
            continue
        if len(script_base) > best_length:
            best_path = script_path
            best_length = len(script_base)
    return best_path


def declared_script_inputs(script_text):
    """
    Paths named on a script's header line "Reads:" or "Loads:"
    (after //// or %% or ##), and on any comment lines that carry
    on from it.
    """
    paths = []
    reading = False
    for line in script_text.split("\n"):
        comment_match = SCRIPT_COMMENT_PATTERN.match(line)
        if comment_match is None:
            if reading:
                break
            continue
        comment = comment_match.group(1)
        key_match = SCRIPT_HEADER_KEY_PATTERN.match(comment)
        if key_match is not None:
            key = key_match.group(1).lower()
            reading = key in ("reads", "loads")
            comment = key_match.group(2)
        if not reading:
            continue
        for path_match in SCRIPT_INPUT_PATH_PATTERN.finditer(comment):
            paths.append(path_match.group(0))
    return paths


def found_script_inputs(script_text):
    """
    Paths a script builds in its code: join(here, "..", "data", "x.json")
    in JavaScript, load('../data/x.mat') in MATLAB.
    """
    paths = []
    for join_match in SCRIPT_JOIN_PATTERN.finditer(script_text):
        parts = re.findall(r'"([^"]*)"', join_match.group(1))
        if len(parts) > 0 and parts[0] == "..":
            paths.append("/".join(parts))
    for load_match in SCRIPT_LOAD_PATTERN.finditer(script_text):
        paths.append(load_match.group(1))
    return paths


def script_input_files(script_path):
    """The data files a script reads, as existing paths."""
    script_text = read_text(script_path)
    named_paths = declared_script_inputs(script_text) + found_script_inputs(script_text)
    input_paths = []
    for named_path in named_paths:
        input_path = Path(os.path.normpath(script_path.parent / named_path))
        if input_path.is_file() and input_path not in input_paths:
            input_paths.append(input_path)
    return input_paths


def script_source_lines(script_text):
    """Header lines naming where a script's data first came from: "Source:"."""
    lines = []
    reading = False
    for line in script_text.split("\n"):
        comment_match = SCRIPT_COMMENT_PATTERN.match(line)
        if comment_match is None:
            if reading:
                break
            continue
        comment = comment_match.group(1)
        key_match = SCRIPT_HEADER_KEY_PATTERN.match(comment)
        if key_match is not None:
            reading = key_match.group(1).lower() == "source"
            comment = key_match.group(2)
        if reading and comment.strip() != "":
            lines.append(comment.strip())
    return lines


def javascript_helpers(file_text, file_path, helpers_root):
    """
    Helper files a JavaScript file requires from the shared helpers,
    as paths inside helpers_root: require(join(homedir(), "javascript", ...))
    and, within the helpers, require("./x.js").
    """
    helper_paths = []
    for helper_match in HELPER_REQUIRE_PATTERN.finditer(file_text):
        parts = re.findall(r'"([^"]*)"', helper_match.group(1))
        helper_paths.append(helpers_root.joinpath(*parts))
    if helpers_root in file_path.parents:
        for relative_match in RELATIVE_REQUIRE_PATTERN.finditer(file_text):
            helper_paths.append(Path(os.path.normpath(file_path.parent / relative_match.group(1))))
    return helper_paths


def all_javascript_helpers(script_path, helpers_root):
    """Every helper a script needs, following the helpers' own requires."""
    needed = []
    waiting = javascript_helpers(read_text(script_path), script_path, helpers_root)
    while len(waiting) > 0:
        helper_path = waiting.pop(0)
        if helper_path in needed:
            continue
        if not helper_path.is_file():
            warn("helper not found: " + str(helper_path))
            continue
        needed.append(helper_path)
        waiting.extend(javascript_helpers(read_text(helper_path), helper_path, helpers_root))
    return needed


def point_helpers_inward(file_text, file_directory, helpers_copy_root):
    """
    Rewrite homedir(), "javascript" as __dirname, "..", ..., "javascript"
    so that a localized copy loads the localized helpers.
    """
    relative_parts = Path(os.path.relpath(helpers_copy_root, file_directory)).parts
    quoted_parts = []
    for relative_part in relative_parts:
        quoted_parts.append('"' + relative_part + '"')
    replacement = "__dirname, " + ", ".join(quoted_parts)
    return HELPER_ROOT_PATTERN.sub(replacement, file_text)


def localized_copy_note(original_path, comment_marker):
    return (
        comment_marker
        + " localized copy, made by makepaper.py from "
        + str(original_path).replace(str(Path.home()), "~")
        + "\n"
    )


def copy_script_localized(script_path, destination_path, helpers_copy_root):
    """Copy a script, pointing any JavaScript helper paths at the localized helpers."""
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    script_text = read_text(script_path)
    if script_path.suffix == ".js":
        script_text = point_helpers_inward(script_text, destination_path.parent, helpers_copy_root)
        note = localized_copy_note(script_path, "////")
        if script_text.startswith("#!"):
            first_line_end = script_text.index("\n") + 1
            script_text = script_text[:first_line_end] + note + script_text[first_line_end:]
        else:
            script_text = note + script_text
    else:
        shutil.copy2(script_path, destination_path)
        return
    write_text_if_changed(destination_path, script_text)


def localize_figure_sources(figure_names):
    """
    For each localized figure, find the script that made it and copy into
    figures/localized-sources/:

        <work directory>/figures/<script>     the script
        <work directory>/data/...             the data it reads, kept where
                                              the script expects it

    and into figures/javascript/ the shared JavaScript helpers the scripts
    use, with package.json and package-lock.json.

    Copied scripts and helpers load helpers from figures/javascript/ instead
    of ~/javascript. Writes README.md and rebuild.zsh in localized-sources.
    Returns the figures that no script was found for.
    """
    sources_root = FIGURE_SOURCES_DIRECTORY
    helpers_root = JAVASCRIPT_HELPERS_DIRECTORY
    helpers_copy_root = FIGURE_HELPERS_DIRECTORY
    sources_root.mkdir(parents=True, exist_ok=True)

    records = []
    unscripted_names = []
    needed_helpers = []
    rebuild_lines = []

    for name in figure_names:
        link_path = LOCALIZED_FIGURE_LINKS_DIRECTORY / name
        if not os.path.exists(link_path):
            continue
        figure_path = Path(os.path.realpath(link_path))
        script_path = find_figure_script(figure_path)
        if script_path is None:
            unscripted_names.append(name)
            continue

        ## the work directory holds figures/, data/, analysis/
        work_directory = script_path.parent.parent
        work_name = work_directory.name
        script_copy_path = sources_root / work_name / script_path.parent.name / script_path.name

        if script_copy_path in [record["script_copy"] for record in records]:
            for record in records:
                if record["script_copy"] == script_copy_path:
                    record["figures"].append(name)
            continue

        say("source for " + name + ": " + script_path.name)
        copy_script_localized(script_path, script_copy_path, helpers_copy_root)
        keep(script_copy_path)

        input_copies = []
        skipped_inputs = []
        for input_path in script_input_files(script_path):
            if work_directory not in input_path.parents:
                skipped_inputs.append((input_path, "outside the work directory"))
                continue
            input_bytes = input_path.stat().st_size
            if input_bytes > MAXIMUM_LOCALIZED_DATA_BYTES:
                skipped_inputs.append((input_path, "larger than the limit for localized data"))
                continue
            input_copy_path = sources_root / work_name / input_path.relative_to(work_directory)
            input_copy_path.parent.mkdir(parents=True, exist_ok=True)
            copy_if_changed(input_path, input_copy_path)
            keep(input_copy_path)
            input_copies.append(input_copy_path)
        for skipped_path, reason in skipped_inputs:
            warn(script_path.name + " reads " + str(skipped_path) + ", not copied: " + reason)

        ## files named on the Source: lines, such as the analysis script
        ## that made the figure data, when they sit in the work directory
        source_lines = script_source_lines(read_text(script_path))
        source_copies = []
        for source_line in source_lines:
            for path_match in SCRIPT_INPUT_PATH_PATTERN.finditer(source_line):
                source_path = Path(os.path.normpath(script_path.parent / path_match.group(0)))
                if not source_path.is_file():
                    continue
                if work_directory not in source_path.parents:
                    continue
                if source_path.stat().st_size > MAXIMUM_LOCALIZED_DATA_BYTES:
                    continue
                source_copy_path = sources_root / work_name / source_path.relative_to(work_directory)
                source_copy_path.parent.mkdir(parents=True, exist_ok=True)
                copy_if_changed(source_path, source_copy_path)
                keep(source_copy_path)
                if source_copy_path not in source_copies:
                    source_copies.append(source_copy_path)

        if script_path.suffix == ".js":
            for helper_path in all_javascript_helpers(script_path, helpers_root):
                if helper_path not in needed_helpers:
                    needed_helpers.append(helper_path)

        records.append(
            {
                "figures": [name],
                "script": script_path,
                "script_copy": script_copy_path,
                "inputs": input_copies,
                "skipped": skipped_inputs,
                "sources": source_lines,
                "source_copies": source_copies,
            }
        )

    ## the shared JavaScript helpers, and what npm needs to install their packages
    for helper_path in needed_helpers:
        helper_copy_path = helpers_copy_root / helper_path.relative_to(helpers_root)
        helper_copy_path.parent.mkdir(parents=True, exist_ok=True)
        helper_text = point_helpers_inward(read_text(helper_path), helper_copy_path.parent, helpers_copy_root)
        write_text_if_changed(helper_copy_path, helper_text)
        keep(helper_copy_path)
    if len(needed_helpers) > 0:
        for package_file_name in ("package.json", "package-lock.json"):
            package_file = helpers_root / package_file_name
            if package_file.is_file():
                copy_if_changed(package_file, helpers_copy_root / package_file_name)
                keep(helpers_copy_root / package_file_name)
        keep(helpers_copy_root / ".gitignore")
        write_text_if_changed(
            helpers_copy_root / ".gitignore",
            "## installed by npm ci\n"
            + "node_modules/\n",
        )
    keep(sources_root / ".gitignore")
    write_text_if_changed(
        sources_root / ".gitignore",
        "## figures remade by rebuild.zsh\n"
        + "*/figures/*.pdf\n"
        + "*/figures/*.svg\n"
        + "*/figures/*.png\n",
    )

    ## rebuild.zsh
    rebuild_lines.append("#!/bin/zsh")
    rebuild_lines.append("## rebuild.zsh: remake this paper's figures from their localized scripts")
    rebuild_lines.append("## written by makepaper.py; run from figures/localized-sources/")
    rebuild_lines.append("")
    rebuild_lines.append("set -e")
    rebuild_lines.append("here=${0:A:h}")
    if len(needed_helpers) > 0:
        rebuild_lines.append("")
        rebuild_lines.append("## JavaScript packages, once")
        rebuild_lines.append("if [[ ! -d $here/../javascript/node_modules ]]; then")
        rebuild_lines.append("    (cd $here/../javascript && npm ci)")
        rebuild_lines.append("fi")
    for record in records:
        script_copy_path = record["script_copy"]
        relative_directory = script_copy_path.parent.relative_to(sources_root)
        rebuild_lines.append("")
        rebuild_lines.append("## " + ", ".join(record["figures"]))
        if script_copy_path.suffix == ".js":
            rebuild_lines.append(
                "(cd $here/" + str(relative_directory) + " && node " + script_copy_path.name + " --noopen)"
            )
        elif script_copy_path.suffix == ".m":
            rebuild_lines.append(
                "## MATLAB, with the author's MATLAB helpers on the path:"
            )
            rebuild_lines.append(
                "## (cd $here/" + str(relative_directory) + ' && matlab -batch "' + script_copy_path.stem + '")'
            )
        else:
            rebuild_lines.append(
                "(cd $here/" + str(relative_directory) + " && python3 " + script_copy_path.name + ")"
            )
    rebuild_path = sources_root / "rebuild.zsh"
    write_text_if_changed(rebuild_path, "\n".join(rebuild_lines) + "\n")
    os.chmod(rebuild_path, 0o755)
    keep(rebuild_path)

    ## README.md
    readme_lines = []
    readme_lines.append("# Figure sources")
    readme_lines.append("")
    readme_lines.append("Written by makepaper.py. Each figure in `figures/localized/` with the script that made it,")
    readme_lines.append("which is copied here; the shared JavaScript helpers are in `figures/javascript/`.")
    readme_lines.append("and the data that script reads. Scripts read only compact figure data;")
    readme_lines.append("where that data came from is named on the script's `Source:` line.")
    readme_lines.append("")
    readme_lines.append("To remake the figures (Unix, with Node.js and rsvg-convert or Playwright):")
    readme_lines.append("")
    readme_lines.append("    ./rebuild.zsh")
    readme_lines.append("")
    readme_lines.append("Remade figures are written beside their scripts, here; `figures/localized/` is left alone.")
    readme_lines.append("MATLAB scripts need the author's MATLAB helpers (`loadcolors`, `print_universal`, ...), which are not included.")
    readme_lines.append("")
    for record in records:
        readme_lines.append("## " + ", ".join("`" + figure_name + "`" for figure_name in record["figures"]))
        readme_lines.append("")
        readme_lines.append("- script: `" + str(record["script_copy"].relative_to(sources_root)) + "`")
        for input_copy in record["inputs"]:
            readme_lines.append("- reads: `" + str(input_copy.relative_to(sources_root)) + "`")
        for skipped_path, reason in record["skipped"]:
            readme_lines.append("- reads, not included (" + reason + "): `" + skipped_path.name + "`")
        if len(record["sources"]) > 0:
            readme_lines.append("- source: " + " ".join(record["sources"]))
        for source_copy in record["source_copies"]:
            readme_lines.append("- made by: `" + str(source_copy.relative_to(sources_root)) + "`")
        readme_lines.append("")
    if len(unscripted_names) > 0:
        readme_lines.append("## Figures without a script here")
        readme_lines.append("")
        for unscripted_name in unscripted_names:
            readme_lines.append("- `" + unscripted_name + "`")
        readme_lines.append("")
    write_text_if_changed(sources_root / "README.md", "\n".join(readme_lines))
    keep(sources_root / "README.md")

    if len(unscripted_names) > 0:
        say("no script found for: " + ", ".join(unscripted_names))

    return unscripted_names


def command_sources(options):
    figure_names, figure_places = collect_localized_names(
        options.files,
        LOCALIZED_FIGURE_PATTERN,
    )
    localize_figure_sources(figure_names)
    return 0


########################################
## cleaning out what is no longer used
########################################

def tex_files_in_use():
    """
    Every top-level .tex file but the outtakes: whatever the paper,
    its wrappers, and its parts might typeset.
    """
    tex_files = []
    for tex_file in sorted(Path(".").glob("*.tex")):
        if tex_file.name.endswith(".outtakes.tex"):
            continue
        tex_files.append(tex_file)
    return tex_files


def macro_built_prefixes(tex_files, pattern):
    """
    For names built by commands, such as
    {figures/localized/figfoo001_dim\\padzero{#1}.pdf}, the literal part
    before the first backslash; files starting with it are kept.
    """
    prefixes = []
    for tex_file in existing_files(tex_files):
        for line in read_text(tex_file).split("\n"):
            if line.lstrip().startswith("%"):
                continue
            line = LINE_END_COMMENT_PATTERN.sub("", line)
            for match in pattern.finditer(line):
                name = match.group(1)
                if "\\" in name:
                    prefix = name.split("\\")[0]
                    if prefix != "" and prefix not in prefixes:
                        prefixes.append(prefix)
    return prefixes


def is_rebuilt_output_of_kept_script(path):
    """A figure that rebuild.zsh remade, beside a script that is kept."""
    if path.suffix not in (".pdf", ".svg", ".png"):
        return False
    script_path = find_figure_script(path)
    if script_path is None:
        return False
    return os.path.normpath(str(script_path)) in kept_localized_paths


def unused_localized_paths(figure_prefixes, input_prefixes):
    """Files and links under the localized directories that nothing wants."""
    unused_paths = []
    directories_and_prefixes = [
        (LOCALIZED_FIGURES_DIRECTORY, figure_prefixes),
        (LOCALIZED_FIGURE_LINKS_DIRECTORY, figure_prefixes),
        (LOCALIZED_INPUTS_DIRECTORY, input_prefixes),
        (LOCALIZED_INPUT_LINKS_DIRECTORY, input_prefixes),
        (FIGURE_SOURCES_DIRECTORY, []),
        (FIGURE_HELPERS_DIRECTORY, []),
    ]
    for directory, prefixes in directories_and_prefixes:
        if not directory.is_dir():
            continue
        for walked_directory, subdirectory_names, file_names in os.walk(directory):
            ## npm's own folder is left to npm
            if "node_modules" in subdirectory_names:
                subdirectory_names.remove("node_modules")
            for file_name in sorted(file_names):
                path = Path(walked_directory) / file_name
                if os.path.normpath(str(path)) in kept_localized_paths:
                    continue
                if file_name == ".DS_Store":
                    continue
                relative_name = str(path.relative_to(directory))
                if any(relative_name.startswith(prefix) for prefix in prefixes):
                    continue
                if directory == FIGURE_SOURCES_DIRECTORY and is_rebuilt_output_of_kept_script(path):
                    continue
                unused_paths.append(path)
    return unused_paths


def remove_empty_directories(directory):
    """Remove directories left empty under directory, deepest first."""
    if not directory.is_dir():
        return
    for walked_directory, subdirectory_names, file_names in os.walk(directory, topdown=False):
        walked_path = Path(walked_directory)
        if walked_path == directory:
            continue
        if "node_modules" in walked_path.parts:
            continue
        if len(os.listdir(walked_path)) == 0:
            walked_path.rmdir()


def command_clean(options):
    """
    Remove localized figures, inputs, figure scripts, data, and helpers
    that no .tex file here uses any more (the outtakes do not count).
    Localizes first, so that everything in use is known and up to date.
    Only copies and links are removed; the originals are never touched.
    """
    tex_files = tex_files_in_use()
    missing_figures, missing_inputs = localize(tex_files)
    if len(missing_figures) + len(missing_inputs) > 0:
        warn("not cleaning while anything is missing (listed above)")
        return 1

    figure_prefixes = macro_built_prefixes(tex_files, LOCALIZED_FIGURE_PATTERN)
    input_prefixes = macro_built_prefixes(tex_files, LOCALIZED_INPUT_PATTERN)
    unused_paths = unused_localized_paths(figure_prefixes, input_prefixes)

    say("")
    if len(unused_paths) == 0:
        say("nothing unused to remove")
        return 0
    for unused_path in unused_paths:
        if options.dry_run:
            say("would remove " + str(unused_path))
        else:
            os.remove(unused_path)
            say("removed " + str(unused_path))
    if not options.dry_run:
        for directory in (
            LOCALIZED_FIGURES_DIRECTORY,
            LOCALIZED_FIGURE_LINKS_DIRECTORY,
            LOCALIZED_INPUTS_DIRECTORY,
            LOCALIZED_INPUT_LINKS_DIRECTORY,
            FIGURE_SOURCES_DIRECTORY,
            FIGURE_HELPERS_DIRECTORY,
        ):
            remove_empty_directories(directory)
    say("")
    if options.dry_run:
        say(str(len(unused_paths)) + " unused; nothing removed (--dry-run)")
    else:
        say(str(len(unused_paths)) + " unused removed")
    return 0


########################################
## local bibliography
########################################

def trim_trailing_comments(entry_text):
    """Drop comment lines and blank lines that trail a bibliography entry."""
    lines = entry_text.rstrip().split("\n")
    while len(lines) > 0:
        last_line = lines[-1].strip()
        if last_line == "" or last_line.startswith("%"):
            lines.pop()
        else:
            break
    return "\n".join(lines) + "\n"


def read_bibliography(bibliography_file):
    """
    Read a .bib file.
    Returns the entries by key (first version of a key wins)
    and a map from alias (the ids field) to key.
    """
    text = read_text(bibliography_file)
    chunks = re.split(r"(?m)^@", text)

    entries_by_key = {}
    keys_by_alias = {}

    for chunk in chunks[1:]:
        head_match = BIBLIOGRAPHY_ENTRY_HEAD_PATTERN.match(chunk)
        if head_match is None:
            continue
        entry_type = head_match.group(1).lower()
        if entry_type in ("comment", "string", "preamble"):
            continue
        key = head_match.group(2)
        if key in entries_by_key:
            continue
        entry_text = "@" + trim_trailing_comments(chunk)
        entries_by_key[key] = entry_text

        aliases_match = BIBLIOGRAPHY_ALIASES_PATTERN.search(entry_text)
        if aliases_match is not None:
            for alias in aliases_match.group(1).split(","):
                alias = alias.strip()
                if alias == "":
                    continue
                if alias not in keys_by_alias:
                    keys_by_alias[alias] = key

    return entries_by_key, keys_by_alias


def collect_cited_keys(tex_files):
    """Every key cited in the given files, in order of first appearance."""
    cited_keys = []
    for tex_file in existing_files(tex_files):
        text = remove_latex_comments(read_text(tex_file))
        for match in CITATION_PATTERN.finditer(text):
            for key in match.group(1).split(","):
                key = re.sub(r"\s+", "", key)
                if key == "" or key == "*":
                    continue
                if key not in cited_keys:
                    cited_keys.append(key)
    return cited_keys


def make_local_bibliography(output_file, tex_files, bibliography_files):
    """
    Write a .bib file holding exactly the entries the given files cite,
    drawn from the master bibliographies.

    Returns the cited keys that no master bibliography holds,
    or None if no master bibliography could be read
    (in which case the existing local file is left alone).
    """
    output_file = Path(output_file)

    bibliographies = []
    for bibliography_file in bibliography_files:
        bibliography_file = Path(bibliography_file).expanduser()
        if not bibliography_file.is_file():
            continue
        entries_by_key, keys_by_alias = read_bibliography(bibliography_file)
        bibliographies.append(
            {
                "file": bibliography_file,
                "entries_by_key": entries_by_key,
                "keys_by_alias": keys_by_alias,
                "number_used": 0,
            }
        )

    if len(bibliographies) == 0:
        warn(
            "no master bibliography found; leaving "
            + str(output_file)
            + " as it is"
        )
        return None

    def look_up(key):
        """
        Find a key in the first bibliography that has it,
        either as an entry's own key or as one of its aliases (ids).
        """
        for bibliography in bibliographies:
            if key in bibliography["entries_by_key"]:
                return bibliography, key
            if key in bibliography["keys_by_alias"]:
                return bibliography, bibliography["keys_by_alias"][key]
        return None, None

    local_entries_by_key = {}
    missing_keys = []

    keys_to_resolve = collect_cited_keys(tex_files)
    position = 0
    while position < len(keys_to_resolve):
        cited_key = keys_to_resolve[position]
        position = position + 1

        bibliography, key = look_up(cited_key)
        if bibliography is None:
            if cited_key not in missing_keys:
                missing_keys.append(cited_key)
            continue
        if key in local_entries_by_key:
            continue

        entry_text = bibliography["entries_by_key"][key]
        local_entries_by_key[key] = entry_text
        bibliography["number_used"] = bibliography["number_used"] + 1

        ## bring along any entry this one inherits from
        for parent_match in BIBLIOGRAPHY_PARENT_PATTERN.finditer(entry_text):
            for parent_key in parent_match.group(1).split(","):
                parent_key = parent_key.strip()
                if parent_key == "":
                    continue
                if parent_key not in keys_to_resolve:
                    keys_to_resolve.append(parent_key)

    local_text_pieces = []
    for key in sorted(local_entries_by_key):
        local_text_pieces.append(local_entries_by_key[key])
    local_text = "\n".join(local_text_pieces)

    write_text_if_changed(output_file, local_text)

    sources = []
    for bibliography in bibliographies:
        if bibliography["number_used"] > 0:
            sources.append(
                str(bibliography["number_used"])
                + " from "
                + bibliography["file"].name
            )
    summary = str(output_file) + " created: " + str(len(local_entries_by_key)) + " entries"
    if len(sources) > 0:
        summary = summary + " (" + ", ".join(sources) + ")"
    say(summary + ".")

    if len(missing_keys) > 0:
        say("cited keys not in any master bibliography (" + str(len(missing_keys)) + "):")
        for missing_key in missing_keys:
            say("  " + missing_key)

    return missing_keys


########################################
## single-line versions
########################################

def single_line_text(latex):
    """One line of text from a LaTeX fragment, for submission forms and websites."""
    text = remove_latex_comments(latex)
    for removal_pattern in SINGLE_LINE_REMOVAL_PATTERNS:
        text = removal_pattern.sub("", text)
    kept_lines = []
    for line in text.split("\n"):
        if line.strip() == "":
            continue
        kept_lines.append(line)
    text = " ".join(kept_lines)
    text = re.sub(r"[ \t]+", " ", text)
    text = text.strip()
    return text + "\n"


def make_single_line_file(tex_file):
    """Write foo.txt, the single-line version of foo.tex. Clobbers foo.txt."""
    tex_file = Path(tex_file)
    output_file = tex_file.with_suffix(".txt")
    write_text_if_changed(output_file, single_line_text(read_text(tex_file)))
    return output_file


########################################
## counting
########################################

def count_todos(tex_file):
    """Number of \\todo{ in a file."""
    return len(TODO_PATTERN.findall(read_text(tex_file)))


def count_lines_words_bytes(tex_files):
    """Lines, words, and bytes across the given files, as wc counts them."""
    number_of_lines = 0
    number_of_words = 0
    number_of_bytes = 0
    for tex_file in tex_files:
        data = Path(tex_file).read_bytes()
        number_of_lines = number_of_lines + data.count(b"\n")
        number_of_words = number_of_words + len(
            data.decode("utf-8", errors="replace").split()
        )
        number_of_bytes = number_of_bytes + len(data)
    return number_of_lines, number_of_words, number_of_bytes


########################################
## reading LaTeX's and biber's logs
########################################

def read_pages_and_bytes(typesetting_log_file):
    """Page count and PDF size from the 'Output written on' line of a .log file."""
    typesetting_log_file = Path(typesetting_log_file)
    if not typesetting_log_file.is_file():
        return None, None
    log_text = read_text(typesetting_log_file)
    start = log_text.rfind("Output written on")
    if start < 0:
        return None, None
    ## the log wraps long lines, so join the next few before matching
    tail = log_text[start : start + 2000].replace("\n", "")
    match = OUTPUT_WRITTEN_PATTERN.search(tail)
    if match is None:
        return None, None
    return int(match.group(1)), int(match.group(2))


def read_missing_citations(bibliography_log_file):
    """
    Keys that biber could not find, from a .blg file.
    Returns None if there is no .blg file.
    """
    bibliography_log_file = Path(bibliography_log_file)
    if not bibliography_log_file.is_file():
        return None
    missing_keys = []
    for line in read_text(bibliography_log_file).split("\n"):
        if "didn't find a database entry for" not in line:
            continue
        match = MISSING_CITATION_PATTERN.search(line)
        if match is None:
            key = "(unreadable key)"
        else:
            key = match.group(1)
        if key not in missing_keys:
            missing_keys.append(key)
    return missing_keys


########################################
## building
########################################

def run_command(command):
    """Run a command with the terminal attached. Returns its exit status."""
    say("--- running: " + " ".join(command))
    try:
        completed = subprocess.run(command)
    except FileNotFoundError:
        warn("command not found: " + command[0])
        return 127
    return completed.returncode


def show_pdf(pdf_file):
    """
    Have Skim reload a PDF and bring it to the front.
    Skim is a macOS application, so this happens only on a Mac.
    """
    if sys.platform != "darwin":
        return

    full_path = os.path.abspath(pdf_file)

    if shutil.which("osascript") is not None:
        completed = subprocess.run(
            ["osascript", "-", full_path],
            input=SKIM_RELOAD_SCRIPT,
            text=True,
        )
        if completed.returncode == 0:
            return
        warn("could not ask Skim to reload; opening the PDF the plain way")

    if shutil.which(PDF_VIEWER_FALLBACK_COMMAND[0]) is None:
        return
    command = list(PDF_VIEWER_FALLBACK_COMMAND)
    command.append(full_path)
    subprocess.run(command)


def build_one_paper(paper_name, target, options, timestamp, full_directory):
    """Build one paper for one target. Returns True if the build succeeded."""
    target_settings = BUILD_TARGETS[target]
    wrapper_name = paper_name + WRAPPER_SEPARATOR + target
    wrapper_file = Path(wrapper_name + ".tex")

    if not wrapper_file.is_file():
        say("skipping " + paper_name + ": no " + str(wrapper_file))
        return True

    say("processing " + paper_name + "...")

    part_files = paper_part_files(paper_name)

    ## local bibliography
    make_local_bibliography(
        paper_name + ".bib",
        part_files,
        options.bibliography_files,
    )

    ## single-line versions of title, logline, abstract, acknowledgments
    for part in SINGLE_LINE_PARTS:
        part_file = Path(paper_name + "." + part + ".tex")
        if part_file.is_file():
            make_single_line_file(part_file)

    ## typeset
    typesetting_command = list(target_settings["typesetting_command"])
    if options.nonstop:
        typesetting_command.append("-interaction=nonstopmode")
        typesetting_command.append("-halt-on-error")
    typesetting_command.append(wrapper_name)

    build_succeeded = True

    status = run_command(typesetting_command)
    if status != 0:
        warn(typesetting_command[0] + " failed for " + wrapper_name + " (exit status " + str(status) + ")")
        build_succeeded = False
        if not options.keep_going:
            return False

    if not options.quick:
        bibliography_command = list(target_settings["bibliography_command"])
        bibliography_command.append(wrapper_name)
        status = run_command(bibliography_command)
        if status != 0:
            warn(bibliography_command[0] + " reported problems for " + wrapper_name + " (exit status " + str(status) + ")")
            build_succeeded = False

        for pass_number in range(target_settings["full_build_extra_passes"]):
            status = run_command(typesetting_command)
            if status != 0:
                warn(typesetting_command[0] + " failed for " + wrapper_name + " (exit status " + str(status) + ")")
                build_succeeded = False
                if not options.keep_going:
                    return False

    ## todos
    number_of_todos = 0
    for part_file in part_files:
        todos_in_file = count_todos(part_file)
        number_of_todos = number_of_todos + todos_in_file
        say(str(part_file) + ": " + str(todos_in_file))

    ## pages and bytes of the PDF
    number_of_pages, number_of_pdf_bytes = read_pages_and_bytes(wrapper_name + ".log")

    ## lines, words, characters of the source
    number_of_lines, number_of_words, number_of_characters = count_lines_words_bytes(part_files)
    say(
        str(number_of_lines)
        + " "
        + str(number_of_words)
        + " "
        + str(number_of_characters)
    )

    ## writing data
    if options.no_log:
        say("Logging is off; no data logged.")
    elif number_of_pages is None or number_of_pdf_bytes is None:
        say("\nWarning! No data logged!\n")
    else:
        measurements = (
            timestamp
            + " "
            + str(number_of_todos)
            + " "
            + str(number_of_pages)
            + " "
            + str(number_of_pdf_bytes)
            + " "
            + str(number_of_lines)
            + " "
            + str(number_of_words)
            + " "
            + str(number_of_characters)
        )

        central_log_directory = Path(options.central_log_directory).expanduser()
        if central_log_directory.is_dir():
            central_log_file = central_log_directory / (
                "%d-%02d.txt" % (options.year, options.month)
            )
            with open(central_log_file, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(
                    measurements
                    + " "
                    + full_directory
                    + " "
                    + paper_name
                    + " "
                    + target
                    + " \n"
                )
        else:
            warn(
                "central log directory "
                + str(central_log_directory)
                + " does not exist; skipping the central log"
            )

        LOCAL_LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)
        local_log_file = LOCAL_LOG_DIRECTORY / ("progress-" + paper_name + "-log")
        with open(local_log_file, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(measurements + "\n")
        say("Data logged")

    ## missing citations, as biber saw them
    missing_citations = read_missing_citations(wrapper_name + ".blg")
    if missing_citations is None:
        say("Number of missing citations: unknown (no " + wrapper_name + ".blg)")
    else:
        note = ""
        if options.quick:
            note = " (from the last full build)"
        say("Number of missing citations = " + str(len(missing_citations)) + note)
        for missing_citation in missing_citations:
            say("  " + missing_citation)

    newpax_file = Path(paper_name + WRAPPER_SEPARATOR + "newpax.tex")
    if newpax_file.is_file():
        say("run lualatex " + str(newpax_file) + " separately if newpax is on")

    ## show the result
    pdf_file = Path(wrapper_name + ".pdf")
    if build_succeeded and pdf_file.is_file() and not options.no_open:
        show_pdf(pdf_file)

    return build_succeeded


def build(target, options):
    """Build every requested paper in the current directory for one target."""
    LOCAL_LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)

    ## which papers
    paper_names = []
    if len(options.papers) > 0:
        for requested in options.papers:
            paper_name = requested
            if paper_name.endswith(".body.tex"):
                paper_name = paper_name[: -len(".body.tex")]
            if not Path(paper_name + ".body.tex").is_file():
                warn("no " + paper_name + ".body.tex here")
                return 1
            paper_names.append(paper_name)
    else:
        for body_file in sorted(Path(".").glob("*.body.tex")):
            paper_names.append(body_file.name[: -len(".body.tex")])

    if len(paper_names) == 0:
        warn("no *.body.tex files here")
        return 1

    ## figures and inputs
    ## (better sharing, and no slow searches by LaTeX)
    files_to_localize = []
    for pattern in (
        "*.body.tex",
        "*" + WRAPPER_SEPARATOR + target + ".tex",
        "*settings.tex",
        "*.appendix.tex",
    ):
        for tex_file in sorted(Path(".").glob(pattern)):
            if tex_file not in files_to_localize:
                files_to_localize.append(tex_file)
    missing_figures, missing_inputs = localize(files_to_localize)
    number_missing = len(missing_figures) + len(missing_inputs)
    if number_missing > 0:
        if options.allow_missing:
            say("Building anyway, as asked; LaTeX will stop at whatever is missing.")
        else:
            warn(
                "stopping before LaTeX: "
                + str(number_missing)
                + " missing, listed above. Nothing was built or logged."
                + " (--allow-missing builds anyway.)"
            )
            return 1

    ## the directory as the shell names it, links unresolved
    full_directory = os.environ.get("PWD", os.getcwd())

    now = datetime.datetime.now()
    options.year = now.year
    options.month = now.month
    timestamp = "%d %d %d %d %d %d" % (
        now.year,
        now.month,
        now.day,
        now.hour,
        now.minute,
        now.second,
    )

    number_failed = 0
    for paper_name in paper_names:
        succeeded = build_one_paper(
            paper_name,
            target,
            options,
            timestamp,
            full_directory,
        )
        if not succeeded:
            number_failed = number_failed + 1

    if number_failed > 0:
        warn(str(number_failed) + " of " + str(len(paper_names)) + " builds had problems")
        return 1
    return 0


########################################
## commands
########################################

def command_build(options):
    return build(options.command, options)


def command_localize(options):
    missing_figures, missing_inputs = localize(options.files)
    if len(missing_figures) + len(missing_inputs) > 0:
        return 1
    return 0


def command_localbib(options):
    if not options.output.endswith(".bib"):
        warn(options.output + " is not a .bib file")
        return 2
    missing_keys = make_local_bibliography(
        options.output,
        options.files,
        options.bibliography_files,
    )
    if missing_keys is None:
        return 1
    if len(missing_keys) > 0:
        return 1
    return 0


def command_singleline(options):
    for tex_file in options.files:
        if not tex_file.endswith(".tex"):
            say(tex_file + " is not a .tex file ... skipping")
            continue
        if not Path(tex_file).is_file():
            warn("no such file: " + tex_file)
            continue
        make_single_line_file(tex_file)
    return 0


def command_todos(options):
    total = 0
    for tex_file in options.files:
        if not Path(tex_file).is_file():
            continue
        todos_in_file = count_todos(tex_file)
        total = total + todos_in_file
        if not options.total:
            say(tex_file + ": " + str(todos_in_file))
    if options.total:
        say(str(total))
    return 0


def make_argument_parser():
    parser = argparse.ArgumentParser(
        prog="makepaper.py",
        description=(
            "Build a paper from its LaTeX sources. Run inside a paper directory. "
            "With no command named, the command is: " + DEFAULT_COMMAND + "."
        ),
    )
    subparsers = parser.add_subparsers(
        dest="command",
        metavar="command",
        required=True,
    )

    for target in BUILD_TARGETS:
        build_parser = subparsers.add_parser(
            target,
            help="build <paper>" + WRAPPER_SEPARATOR + target + ".pdf for every paper here, or for the papers named",
        )
        build_parser.add_argument(
            "papers",
            nargs="*",
            metavar="PAPER",
            help="a paper to build, as foo or foo.body.tex (default: every *.body.tex)",
        )
        build_parser.add_argument(
            "-q",
            "--quick",
            "-quick",
            action="store_true",
            help="one typesetting pass only; no bibliography run",
        )
        build_parser.add_argument(
            "--nonstop",
            action="store_true",
            help="do not stop to ask at LaTeX errors; halt at the first one",
        )
        build_parser.add_argument(
            "--keep-going",
            action="store_true",
            help="carry on through the remaining passes even if one fails",
        )
        build_parser.add_argument(
            "--allow-missing",
            action="store_true",
            help="build even if some figures or inputs cannot be found",
        )
        build_parser.add_argument(
            "--no-open",
            action="store_true",
            help="do not open the finished PDF in the viewer",
        )
        build_parser.add_argument(
            "--no-log",
            action="store_true",
            help="do not record writing data for this build",
        )
        build_parser.add_argument(
            "--bib",
            dest="bibliography_files",
            action="append",
            metavar="FILE",
            help="master bibliography to draw on; repeat for several (default: paperverse.bib)",
        )
        build_parser.add_argument(
            "--central-log-directory",
            default=str(CENTRAL_LOG_DIRECTORY),
            metavar="DIRECTORY",
            help="where the monthly writing logs live (default: %(default)s)",
        )
        build_parser.set_defaults(handler=command_build)

    localize_parser = subparsers.add_parser(
        "localize",
        help="localize the figures and inputs the given files refer to",
    )
    localize_parser.add_argument("files", nargs="+", metavar="FILE.tex")
    localize_parser.set_defaults(handler=command_localize)

    sources_parser = subparsers.add_parser(
        "sources",
        help="copy the scripts and data behind the localized figures the given files refer to into " + str(FIGURE_SOURCES_DIRECTORY),
    )
    sources_parser.add_argument("files", nargs="+", metavar="FILE.tex")
    sources_parser.set_defaults(handler=command_sources)

    clean_parser = subparsers.add_parser(
        "clean",
        help="remove localized figures, inputs, figure scripts, data, and helpers that no .tex file here uses (outtakes aside)",
    )
    clean_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="list what would be removed, and remove nothing",
    )
    clean_parser.set_defaults(handler=command_clean)

    localbib_parser = subparsers.add_parser(
        "localbib",
        help="write a .bib file holding exactly what the given files cite",
    )
    localbib_parser.add_argument("output", metavar="OUTPUT.bib")
    localbib_parser.add_argument("files", nargs="+", metavar="FILE.tex")
    localbib_parser.add_argument(
        "--bib",
        dest="bibliography_files",
        action="append",
        metavar="FILE",
        help="master bibliography to draw on; repeat for several",
    )
    localbib_parser.set_defaults(handler=command_localbib)

    singleline_parser = subparsers.add_parser(
        "singleline",
        help="write foo.txt, a single-line version of foo.tex",
    )
    singleline_parser.add_argument("files", nargs="+", metavar="FILE.tex")
    singleline_parser.set_defaults(handler=command_singleline)

    todos_parser = subparsers.add_parser(
        "todos",
        help="count \\todo{ in the given files",
    )
    todos_parser.add_argument("files", nargs="+", metavar="FILE.tex")
    todos_parser.add_argument(
        "--total",
        action="store_true",
        help="print only the total",
    )
    todos_parser.set_defaults(handler=command_todos)

    parser.known_commands = list(subparsers.choices)

    return parser


def main():
    parser = make_argument_parser()

    ## with no command named, build
    arguments = sys.argv[1:]
    known_commands = list(parser.known_commands)
    names_a_command = False
    if len(arguments) > 0:
        if arguments[0] in known_commands:
            names_a_command = True
        if arguments[0] in ("-h", "--help"):
            names_a_command = True
    if not names_a_command:
        arguments = [DEFAULT_COMMAND] + arguments

    options = parser.parse_args(arguments)
    if getattr(options, "bibliography_files", None) is None:
        options.bibliography_files = list(BIBLIOGRAPHY_FILES)
    return options.handler(options)


if __name__ == "__main__":
    sys.exit(main())
