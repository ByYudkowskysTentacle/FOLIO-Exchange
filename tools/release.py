"""Make the files of a release that installs can update to, and check them once signed.

Run it with the repository's own Python (docs/updates-plan.md, "Release checklist"):

    .venv/Scripts/python tools/release.py prepare vX.Y.Z [--out FOLDER]
    .venv/Scripts/python tools/release.py verify FOLDER

``prepare`` refuses unless the tag ``vX.Y.Z`` exists, this checkout is at the commit it names with nothing changed,
and the tag's ``__version__`` (src/folio_exchange/__init__.py) and ``version`` (pyproject.toml) are both ``X.Y.Z``.
It then writes ``folio-exchange-X.Y.Z.zip`` (``git archive`` of the tag, with line endings as committed whatever
``core.autocrlf`` says) and ``SHA256SUMS`` (LF, UTF-8, no byte order mark) to a new folder outside the repository,
and checks the zip as an update would use it.

``verify`` checks ``SHA256SUMS.sig`` with the app's own code (``selfupdate.signed_sums``) against
``updates.RELEASE_KEY``, each line of ``SHA256SUMS``, every listed file's SHA-256, and the zip again.

Signing stays a manual step on the offline computer that holds the release key. This script never reads, asks for
or stores a private key, and never uploads anything: the only program it runs is git, to read the repository and
make the zip.
"""
from __future__ import annotations

import argparse
import codecs
import hashlib
import hmac
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))      # this checkout's code, whichever copy the Python has installed

from folio_exchange import selfupdate, updates  # noqa: E402

PACKAGE_FILE = "src/folio_exchange/__init__.py"
PROJECT_FILE = "pyproject.toml"
CONSTRAINTS = "constraints.txt"
SUMS, SIG = selfupdate.SUMS, selfupdate.SIG
DEFAULT_OUT = Path.home() / "folio-exchange-releases"
SIGN = "openssl pkeyutl -sign -rawin -inkey <private key file> -in SHA256SUMS -out SHA256SUMS.sig"
# Git settings for the zip: the files as committed (.gitattributes still applies), on any computer. Without them a
# Windows git with core.autocrlf=true writes CRLF into every text file, unlike the zip GitHub makes of the tag.
ARCHIVE_CONFIG = ("-c", "core.autocrlf=false", "-c", "core.eol=lf")

_PLAIN = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
_DUNDER = re.compile(r"""^__version__\s*=\s*["']([^"']*)["']""", re.M)
_PROJECT_VERSION = re.compile(r"""version\s*=\s*["']([^"']*)["']\s*(#.*)?""")
_ZIP = re.compile(r"folio-exchange-(\d+\.\d+\.\d+)\.zip")
_COMMIT = re.compile(r"[0-9a-f]{40}")


class Refused(Exception):
    """A step that can't go on, with what to do about it."""


# ------------------------------------------------------------------ versions
def release_version(tag: str) -> str:
    """``X.Y.Z`` from a tag of exactly the form installs look for, ``vX.Y.Z``, with no leading zeros."""
    m = _PLAIN.fullmatch(tag[1:]) if tag.startswith("v") else None
    if m is None or updates.tag_version(tag) is None or selfupdate.tag_version(tag) is None:
        raise Refused(f"{tag} isn't a release tag. Installs look only at tags such as v1.2.3: a v, then three "
                      "numbers with no suffix such as .dev1.")
    return tag[1:]


def package_version(text: str) -> str | None:
    """``__version__`` in src/folio_exchange/__init__.py."""
    m = _DUNDER.search(text)
    return m[1] if m else None


def project_version(text: str) -> str | None:
    """``version`` in pyproject.toml's [project] table."""
    table = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            table = line.split("#", 1)[0].strip()
        elif table == "[project]":
            m = _PROJECT_VERSION.fullmatch(line)
            if m:
                return m[1]
    return None


def is_plain(version: str | None) -> bool:
    """Whether ``version`` is a plain X.Y.Z. ``updates.running_version`` reads 0.3.0.dev1 as 0.3.0, so a version
    with a suffix would count as the release itself."""
    return bool(version) and _PLAIN.fullmatch(version) is not None


# ------------------------------------------------------------------ git
def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, stdin=subprocess.DEVNULL)


def _git_text(repo: Path, *args: str) -> str:
    r = _git(repo, *args)
    if r.returncode != 0:
        said = [ln for ln in r.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
        raise Refused(f"git {args[0]} didn't work ({said[-1].strip() if said else f'exit code {r.returncode}'}).")
    return r.stdout.decode("utf-8", "replace")


def _repo_folders(repo: Path) -> list[Path]:
    """This checkout's folder and, for a worktree, the main checkout's."""
    top = Path(_git_text(repo, "rev-parse", "--show-toplevel").strip())
    common = (top / _git_text(repo, "rev-parse", "--git-common-dir").strip()).resolve()
    return [top.resolve(), *([common.parent] if common.name == ".git" else [])]


def _inside(path: Path, folder: Path) -> bool:
    return os.path.normcase(str(path)) == os.path.normcase(str(folder)) or \
        os.path.normcase(str(path)).startswith(os.path.normcase(str(folder)).rstrip("\\/") + os.sep)


def tag_commit(repo: Path, tag: str) -> str | None:
    """The commit ``refs/tags/<tag>`` names, or None when there's no such tag."""
    r = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    return r.stdout.decode("ascii", "replace").strip() if r.returncode == 0 else None


# ------------------------------------------------------------------ the files
def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def sums_text(digests: dict[str, str]) -> bytes:
    """``SHA256SUMS`` as sha256sum writes it: ``<hash>  <name>``, one file a line, LF, UTF-8 with no BOM."""
    return "".join(f"{digest}  {name}\n" for name, digest in sorted(digests.items())).encode("utf-8")


def read_sums(raw: bytes) -> tuple[dict[str, str], list[str]]:
    """What ``SHA256SUMS`` lists, read line by line as the app reads it, and every way it differs from the
    layout ``sums_text`` writes. The app skips a line it can't read, so a file in another layout loses its
    checksums without a word: as UTF-16 (PowerShell 5.1's ``>``), with a byte order mark, or as Get-FileHash
    prints them."""
    problems: list[str] = []
    if raw.startswith((codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        problems.append(f"{SUMS} starts with a byte order mark (UTF-16, as PowerShell 5.1's > writes, or UTF-8 "
                        "with a BOM). It must be UTF-8 with no BOM.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        problems.append(f"{SUMS} isn't UTF-8.")
        return {}, problems
    if "\r" in text:
        problems.append(f"{SUMS} has Windows (CRLF) line endings. It must have LF.")
    listed: dict[str, str] = {}
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        m = selfupdate._SUM_LINE.match(line.strip())
        if m is None:
            problems.append(f"Line {number} of {SUMS} isn't '<64 hex digits>  <file name>', so the app skips it: "
                            f"{line.strip()[:100]!r}")
        elif m[2].strip() in listed:
            problems.append(f"{SUMS} lists {m[2].strip()} more than once.")
        else:
            listed[m[2].strip()] = m[1].lower()
    return listed, problems


def check_zip(path: Path, version: str, commit: str | None = None) -> list[str]:
    """Why ``path`` isn't the source zip of ``version`` an update can build from, or an empty list."""
    prefix = f"FOLIO-Exchange-{version}/"
    if path.stat().st_size > selfupdate.MAX_ZIP_BYTES:
        return [f"{path.name} is larger than the {selfupdate.MAX_ZIP_BYTES // (1024 * 1024)} MB an update "
                "downloads."]
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        return [f"{path.name} isn't a zip file."]
    problems: list[str] = []
    with z:
        names = z.namelist()
        outside = [n for n in names if not n.startswith(prefix)]
        if not names or outside:
            problems.append(f"Everything in {path.name} must be in the folder {prefix}"
                            + (f", but {outside[0]} isn't." if outside else ", but it's empty."))
        for inner, read, what in ((PACKAGE_FILE, package_version, "__version__"),
                                  (PROJECT_FILE, project_version, "version")):
            if prefix + inner not in names:
                problems.append(f"{path.name} has no {prefix}{inner}.")
                continue
            found = read(z.read(prefix + inner).decode("utf-8", "replace"))
            if found != version:
                problems.append(f"{what} in {path.name}'s {inner} is {found or 'missing'}, not {version}. The "
                                "update would build, then stop when the new version reports another number.")
        if prefix + CONSTRAINTS not in names:
            problems.append(f"{path.name} has no {prefix}{CONSTRAINTS}, so an update wouldn't install the "
                            "versions the tests pass with.")
        comment = z.comment.decode("ascii", "replace").strip()
        if not _COMMIT.fullmatch(comment):
            problems.append(f"{path.name} doesn't name its commit in the zip's comment, as git archive of a tag "
                            "does (install.ps1 reads it).")
        elif commit is not None and comment != commit:
            problems.append(f"{path.name} was made from commit {comment[:12]}, but the tag v{version} is commit "
                            f"{commit[:12]}.")
        broken = z.testzip()
        if broken:
            problems.append(f"{path.name} is damaged: {broken} doesn't match its CRC.")
    return problems


# ------------------------------------------------------------------ prepare
def prepare(tag: str, out: Path | None = None, *, repo: Path = ROOT, say=print) -> Path:
    """Write the source zip and ``SHA256SUMS`` of ``tag`` to ``out`` (``~/folio-exchange-releases/<tag>``), a new
    or empty folder outside the repository. Returns the folder. Raises ``Refused`` with nothing written."""
    version = release_version(tag)
    commit = tag_commit(repo, tag)
    if commit is None:
        raise Refused(f"There's no tag {tag}. Tag the release commit first (git tag {tag}), then push it.")
    head = _git_text(repo, "rev-parse", "HEAD").strip()
    if head != commit:
        raise Refused(f"{tag} is commit {commit[:12]}, but this checkout is at {head[:12]}. Check out the tag "
                      f"first: git switch --detach {tag}")
    changed = _git_text(repo, "status", "--porcelain", "--untracked-files=all").rstrip()
    if changed:
        raise Refused("This checkout has changes that aren't in the tag, so what you tested isn't what would be "
                      f"released. Commit or remove them first:\n{changed}")
    for inner, read, what in ((PACKAGE_FILE, package_version, "__version__"),
                              (PROJECT_FILE, project_version, "version")):
        found = read(_git_text(repo, "show", f"{commit}:{inner}"))
        if found != version:
            raise Refused(f"{what} in {inner} is {found or 'missing'} at {tag}, not {version}. Raise __version__ "
                          "and pyproject.toml's version together, commit, and tag that commit.")

    out = Path(out if out is not None else DEFAULT_OUT / tag).expanduser().resolve()
    for folder in _repo_folders(repo):
        if _inside(out, folder):
            raise Refused(f"{out} is inside the repository ({folder}). Choose a folder outside it with --out.")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise Refused(f"{out} already has something in it. Delete it or choose another folder with --out, so no "
                      "file from an earlier attempt is attached by mistake.")
    out.mkdir(parents=True, exist_ok=True)

    archive, sums = out / selfupdate.zip_name(version), out / SUMS
    try:
        _git_text(repo, *ARCHIVE_CONFIG, "archive", "--format=zip", f"--prefix=FOLIO-Exchange-{version}/",
                  "-o", str(archive), commit)
        problems = check_zip(archive, version, commit)
        if problems:
            raise Refused("The zip git made can't be released:\n" + "\n".join(f"- {p}" for p in problems))
        digest = sha256(archive)
        sums.write_bytes(sums_text({archive.name: digest}))
        listed, problems = read_sums(sums.read_bytes())
        if problems or listed != {archive.name: digest}:          # the app must read back what was written
            raise Refused(f"{SUMS} didn't read back as written:\n" + "\n".join(f"- {p}" for p in problems))
    except BaseException:
        archive.unlink(missing_ok=True)
        sums.unlink(missing_ok=True)
        raise

    say(f"Wrote the files of {tag} (commit {commit[:12]}) to {out}:")
    say(f"  {archive.name}  {archive.stat().st_size:,} bytes, SHA-256 {digest}")
    say(f"  {SUMS}")
    say("Next, on the offline computer that holds the release key, sign SHA256SUMS with OpenSSL 3:")
    say(f"  {SIGN}")
    say(f"Put SHA256SUMS.sig in {out}, then check the folder before attaching anything:")
    say(f'  "{sys.executable}" "{Path(__file__).resolve()}" verify "{out}"')
    return out


# ------------------------------------------------------------------ verify
def verify(folder: Path, *, key: bytes | None = None, repo: Path = ROOT, say=print) -> dict:
    """Check a signed release folder as an install will: ``SHA256SUMS.sig`` against ``key`` (by default
    ``updates.RELEASE_KEY``) with ``selfupdate.signed_sums``, each line of ``SHA256SUMS``, every file it lists and
    the source zip. Returns {version, attach, unlisted}. Raises ``Refused`` with every problem found."""
    folder = Path(folder)
    key = updates.RELEASE_KEY if key is None else key
    if not key:
        raise Refused("updates.RELEASE_KEY isn't set in this checkout, so there's no key to check against.")
    if not folder.is_dir():
        raise Refused(f"{folder} isn't a folder.")
    raw: dict[str, bytes] = {}
    for name in (SUMS, SIG):
        path = folder / name
        if not path.is_file():
            raise Refused(f"{path} isn't there." + (f" Sign {SUMS} on the offline computer: {SIGN}"
                                                     if name == SIG else ""))
        if path.stat().st_size > selfupdate.MAX_SMALL_BYTES:
            raise Refused(f"{name} is larger than the {selfupdate.MAX_SMALL_BYTES // 1024} KB an update downloads.")
        raw[name] = path.read_bytes()
    try:
        listed = selfupdate.signed_sums(raw[SUMS], raw[SIG], key)        # the app's own check
    except selfupdate.Stopped:
        raise Refused(f"{SIG} isn't a signature of this {SUMS} made with the release key in updates.RELEASE_KEY. "
                      f"Sign {SUMS} again on the offline computer, and don't change it after signing.") from None

    _, problems = read_sums(raw[SUMS])
    zips = sorted(n for n in listed if _ZIP.fullmatch(n))
    if len(zips) != 1:
        problems.append(f"{SUMS} must list one folio-exchange-X.Y.Z.zip, and it lists "
                        f"{', '.join(zips) if zips else 'none'}.")
    for name, want in sorted(listed.items()):
        path = folder / name
        if not path.is_file():
            problems.append(f"{SUMS} lists {name}, which isn't in {folder}.")
        elif not hmac.compare_digest(sha256(path), want):
            problems.append(f"{name} doesn't match its checksum in {SUMS}.")
    version = _ZIP.fullmatch(zips[0])[1] if len(zips) == 1 else None
    if version is not None and (folder / zips[0]).is_file():
        problems += check_zip(folder / zips[0], version, tag_commit(repo, f"v{version}"))
    if problems:
        raise Refused(f"{folder} isn't ready to release:\n" + "\n".join(f"- {p}" for p in problems))

    attach = sorted(listed) + [SUMS, SIG]
    unlisted = sorted(p.name for p in folder.iterdir() if p.name not in attach)
    say(f"{SIG} checks out against updates.RELEASE_KEY, and every file matches {SUMS}.")
    say(f"Attach these to the release v{version}, and nothing else:")
    for name in attach:
        say(f"  {name}")
    if unlisted:
        say(f"Not in {SUMS}, so an install wouldn't check them: {', '.join(unlisted)}. Don't attach them.")
    return {"version": version, "attach": attach, "unlisted": unlisted}


# ------------------------------------------------------------------ the command line
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="release.py", description="Make and check the files of a FOLIO-Exchange release (docs/updates-plan.md, "
                                       "\"Release checklist\"). Signing stays a manual, offline step.")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare", help="write the source zip and SHA256SUMS of a tag to a folder")
    p.add_argument("tag", help="the release tag, such as v0.3.0")
    p.add_argument("--out", type=Path, help="a new or empty folder outside the repository "
                                            "(default: ~/folio-exchange-releases/<tag>)")
    v = commands.add_parser("verify", help="check a folder's SHA256SUMS.sig, SHA256SUMS and files")
    v.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            prepare(args.tag, args.out)
        else:
            verify(args.folder)
    except Refused as exc:
        print(f"Stopped. {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
