"""The release helper (tools/release.py) and the version rule it relies on. Each test makes a throwaway git
repository and a throwaway Ed25519 key pair in memory: no real key, tag or release is touched, and nothing goes
online."""
import ast
import codecs
import hashlib
import importlib.util
import subprocess
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import folio_exchange
from folio_exchange import selfupdate, updates

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "release.py"
_spec = importlib.util.spec_from_file_location("release_tool", TOOL)
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)

VERSION = "0.3.0"
TAG = f"v{VERSION}"
ZIP = f"folio-exchange-{VERSION}.zip"


# ------------------------------------------------------------------ the version rule
def test_version_strings_agree_and_are_plain():
    """__version__ and pyproject.toml's version are the same plain X.Y.Z. A release tag must match both, and the
    app reads 0.3.0.dev1 as 0.3.0 (updates.running_version), so main never carries a suffix."""
    project = release.project_version((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package = release.package_version((ROOT / release.PACKAGE_FILE).read_text(encoding="utf-8"))
    assert project == package == folio_exchange.__version__
    assert release.is_plain(folio_exchange.__version__), folio_exchange.__version__
    assert updates.version_text(updates.running_version()) == folio_exchange.__version__


def test_version_readers():
    text = '[tool.other]\nversion = "9.9.9"\n\n[project]\nname = "x"\nversion = "1.2.3"  # the release\n[tool.x]\n'
    assert release.project_version(text) == "1.2.3"
    assert release.project_version('[project]\nname = "x"\n') is None
    assert release.package_version('"""Doc."""\n__version__ = "1.2.3"\n') == "1.2.3"
    assert [v for v in ("1.2.3", "0.3.0", "10.0.0", "0.3.0.dev1", "0.3", "01.2.3", "0.3.0rc1", "", None)
            if release.is_plain(v)] == ["1.2.3", "0.3.0", "10.0.0"]


@pytest.mark.parametrize("tag", ["0.3.0", "v0.3", "v0.3.0.dev1", "v01.3.0", "v0.3.0-rc1", "V0.3.0", "release-0.3.0"])
def test_tags_installs_ignore_are_refused(tag):
    with pytest.raises(release.Refused, match="isn't a release tag"):
        release.release_version(tag)
    assert release.main(["prepare", tag]) == 1


# ------------------------------------------------------------------ a throwaway repository and key
@pytest.fixture(autouse=True)
def git_alone(tmp_path, monkeypatch):
    """git with none of this computer's settings (core.autocrlf, signing, hooks) and a made-up author."""
    empty = tmp_path / "gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Release Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "release-test@example.invalid")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def make_repo(folder: Path, *, package=VERSION, project=VERSION, constraints=True, tag=TAG) -> Path:
    """A repository shaped like this one, at one commit, tagged."""
    files = {
        release.PACKAGE_FILE: f'"""FOLIO-Exchange."""\n__version__ = "{package}"\n',
        release.PROJECT_FILE: f'[build-system]\nrequires = ["setuptools"]\n\n[project]\nname = "folio-exchange"\n'
                              f'version = "{project}"\n',
        ".gitattributes": "*.cmd text eol=crlf\n",
        "installer/install.cmd": "@echo off\nexit /b 0\n",
    }
    if constraints:
        files[release.CONSTRAINTS] = "requests==2.32.3\n"
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    git(folder.parent, "init", "-q", str(folder))
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "Release")
    if tag:
        git(folder, "tag", tag)
    return folder


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo")


@pytest.fixture
def key():
    private = Ed25519PrivateKey.generate()
    return private, private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def sign(folder: Path, private) -> None:
    """The offline step, as `openssl pkeyutl -sign -rawin` does it: the 64 raw signature bytes."""
    (folder / release.SIG).write_bytes(private.sign((folder / release.SUMS).read_bytes()))


def prepared(repo: Path, tmp_path: Path, private) -> Path:
    out = release.prepare(TAG, tmp_path / "out", repo=repo, say=lambda *_: None)
    sign(out, private)
    return out


class Asset:
    def __init__(self, body: bytes):
        self.status_code, self.headers, self.body = 200, {"Content-Length": str(len(body))}, body

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def close(self):
        pass


class ReleaseAssets:
    """GitHub's release download, serving the files of a release folder."""

    def __init__(self, folder: Path):
        self.folder, self.urls = folder, []

    def get(self, url, **kw):
        self.urls.append(url)
        assert url.startswith(f"{selfupdate.RELEASES}/download/{TAG}/")
        return Asset((self.folder / url.rsplit("/", 1)[-1]).read_bytes())


# ------------------------------------------------------------------ prepare and verify
def test_a_prepared_and_signed_release_is_one_the_app_installs(repo, tmp_path, key, monkeypatch):
    calls = []
    real = release._git
    monkeypatch.setattr(release, "_git", lambda r, *args: calls.append(args) or real(r, *args))
    said = []
    out = release.prepare(TAG, tmp_path / "out", repo=repo, say=said.append)

    assert sorted(p.name for p in out.iterdir()) == [release.SUMS, ZIP]
    digest = hashlib.sha256((out / ZIP).read_bytes()).hexdigest()
    assert (out / release.SUMS).read_bytes() == f"{digest}  {ZIP}\n".encode("ascii")    # LF, no BOM
    with zipfile.ZipFile(out / ZIP) as z:
        assert all(n.startswith(f"FOLIO-Exchange-{VERSION}/") for n in z.namelist())
        assert z.comment.decode() == git(repo, "rev-parse", f"{TAG}^{{commit}}")      # install.ps1 reads it
    assert any(release.SIGN in line for line in said) and any("verify" in line for line in said)

    # Only git, and only to read the repository and make the zip: nothing pushed, fetched or uploaded.
    subcommands = {next(a for i, a in enumerate(args) if a != "-c" and (i == 0 or args[i - 1] != "-c"))
                   for args in calls}
    assert subcommands <= {"rev-parse", "status", "show", "archive"}, subcommands

    sign(out, key[0])
    got = release.verify(out, key=key[1], repo=repo, say=said.append)
    assert got == {"version": VERSION, "attach": [ZIP, release.SUMS, release.SIG], "unlisted": []}

    # The app's own download takes it: the signature, the listing and the zip's checksum.
    dest = tmp_path / "download"
    dest.mkdir()
    archive = selfupdate.fetch_release(TAG, dest, key=key[1], http=ReleaseAssets(out))
    assert archive.read_bytes() == (out / ZIP).read_bytes()


def test_the_zip_keeps_line_endings_as_committed(repo, tmp_path):
    """Regression: with core.autocrlf=true (the default of Git for Windows), a plain git archive writes CRLF into
    every text file, unlike the zip GitHub makes of the tag. The helper's zip is the same on any computer."""
    git(repo, "config", "core.autocrlf", "true")
    plain = tmp_path / "plain.zip"
    git(repo, "archive", "--format=zip", "-o", str(plain), TAG)
    with zipfile.ZipFile(plain) as z:
        assert b"\r\n" in z.read(release.PROJECT_FILE)                       # what the setting does unasked
    out = release.prepare(TAG, tmp_path / "out", repo=repo, say=lambda *_: None)
    with zipfile.ZipFile(out / ZIP) as z:
        prefix = f"FOLIO-Exchange-{VERSION}/"
        assert b"\r" not in z.read(prefix + release.PROJECT_FILE)
        assert z.read(prefix + "installer/install.cmd") == b"@echo off\r\nexit /b 0\r\n"   # .gitattributes holds


@pytest.mark.parametrize("change, said", [
    ("no tag", "There's no tag v0.3.0"),
    ("a later commit", "Check out the tag first"),
    ("a changed file", "changes that aren't in the tag"),
    ("a new file", "changes that aren't in the tag"),
    ("__version__", "__version__ in src/folio_exchange/__init__.py is 0.3.0.dev1 at v0.3.0"),
    ("pyproject.toml", "version in pyproject.toml is 0.2.9 at v0.3.0"),
    ("no constraints.txt", "has no FOLIO-Exchange-0.3.0/constraints.txt"),
    ("out in the repository", "is inside the repository"),
    ("out not empty", "already has something in it"),
])
def test_prepare_refuses_and_leaves_nothing_to_attach(tmp_path, change, said):
    kw = {"tag": None} if change == "no tag" else {"package": "0.3.0.dev1"} if change == "__version__" else \
        {"project": "0.2.9"} if change == "pyproject.toml" else {"constraints": False} \
        if change == "no constraints.txt" else {}
    repo = make_repo(tmp_path / "repo", **kw)
    out = tmp_path / "out"
    if change == "a later commit":
        (repo / "NEWS").write_text("more\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "After the tag")
    elif change == "a changed file":
        (repo / release.CONSTRAINTS).write_text("requests==2.0.0\n", encoding="utf-8")
    elif change == "a new file":
        (repo / "notes.txt").write_text("not committed\n", encoding="utf-8")
    elif change == "out in the repository":
        out = repo / "dist-release"
    elif change == "out not empty":
        out.mkdir()
        (out / release.SIG).write_bytes(b"from an earlier attempt")
    with pytest.raises(release.Refused) as exc:
        release.prepare(TAG, out, repo=repo, say=lambda *_: None)
    assert said in str(exc.value)
    left = sorted(p.name for p in out.iterdir()) if out.is_dir() else []
    assert left == ([release.SIG] if change == "out not empty" else [])


def _resign(out: Path, private, sums: bytes) -> None:
    (out / release.SUMS).write_bytes(sums)
    sign(out, private)


@pytest.mark.parametrize("damage, said", [
    ("another key", "isn't a signature of this SHA256SUMS"),
    ("sums changed after signing", "isn't a signature of this SHA256SUMS"),
    ("zip changed after signing", f"{ZIP} doesn't match its checksum"),
    ("no signature", "SHA256SUMS.sig isn't there"),
    ("utf-16", "byte order mark"),
    ("utf-8 with a bom", "byte order mark"),
    ("crlf", "Windows (CRLF) line endings"),
    ("get-filehash", "isn't '<64 hex digits>  <file name>'"),
    ("listed file missing", "lists notes.txt, which isn't in"),
    ("another version's name", "Everything in folio-exchange-0.3.1.zip must be in the folder FOLIO-Exchange-0.3.1/"),
    ("tag moved", "but the tag v0.3.0 is commit"),
])
def test_verify_refuses_what_an_install_would(repo, tmp_path, key, damage, said):
    out = prepared(repo, tmp_path, key[0])
    sums = (out / release.SUMS).read_bytes()
    text = sums.decode("ascii")
    if damage == "another key":
        sign(out, Ed25519PrivateKey.generate())
    elif damage == "sums changed after signing":
        (out / release.SUMS).write_bytes(sums + b"0" * 64 + b"  extra.txt\n")
    elif damage == "zip changed after signing":
        with open(out / ZIP, "ab") as fh:
            fh.write(b"\0")
    elif damage == "no signature":
        (out / release.SIG).unlink()
    elif damage == "utf-16":                                   # PowerShell 5.1: Get-Content ... > SHA256SUMS
        _resign(out, key[0], text.encode("utf-16"))
    elif damage == "utf-8 with a bom":
        _resign(out, key[0], codecs.BOM_UTF8 + sums)
    elif damage == "crlf":
        _resign(out, key[0], sums.replace(b"\n", b"\r\n"))
    elif damage == "get-filehash":                             # Get-FileHash's own layout
        digest = text.split()[0].upper()
        _resign(out, key[0], f"\r\nAlgorithm       Hash{' ' * 60}Path\r\n---------       ----\r\n"
                             f"SHA256          {digest}       C:\\release\\{ZIP}\r\n".encode())
    elif damage == "listed file missing":
        _resign(out, key[0], sums + b"1" * 64 + b"  notes.txt\n")
    elif damage == "another version's name":
        (out / ZIP).rename(out / "folio-exchange-0.3.1.zip")
        _resign(out, key[0], sums.replace(ZIP.encode(), b"folio-exchange-0.3.1.zip"))
    elif damage == "tag moved":
        (repo / "NEWS").write_text("more\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "After the tag")
        git(repo, "tag", "-f", TAG)
    with pytest.raises(release.Refused) as exc:
        release.verify(out, key=key[1], repo=repo, say=lambda *_: None)
    assert said in str(exc.value)


def test_files_not_in_the_sums_are_named_not_attached(repo, tmp_path, key):
    out = prepared(repo, tmp_path, key[0])
    (out / "public.pem").write_text("the public key, for openssl\n", encoding="utf-8")
    said = []
    got = release.verify(out, key=key[1], repo=repo, say=said.append)
    assert got["attach"] == [ZIP, release.SUMS, release.SIG] and got["unlisted"] == ["public.pem"]
    assert any("public.pem" in line and "Don't attach" in line for line in said)


def test_verify_checks_against_the_release_key_in_the_code(repo, tmp_path, key, monkeypatch, capsys):
    out = prepared(repo, tmp_path, key[0])
    monkeypatch.setattr(release, "tag_commit", lambda *_: None)      # this repository's own tags don't come into it
    assert release.main(["verify", str(out)]) == 1                   # signed with the throwaway key, not the real one
    assert "isn't a signature" in capsys.readouterr().err
    monkeypatch.setattr(updates, "RELEASE_KEY", key[1])
    assert release.main(["verify", str(out)]) == 0
    assert "Attach these to the release v0.3.0" in capsys.readouterr().out
    monkeypatch.setattr(updates, "RELEASE_KEY", None)
    assert release.main(["verify", str(out)]) == 1
    assert "updates.RELEASE_KEY isn't set" in capsys.readouterr().err


def test_the_helper_never_handles_a_private_key_or_the_network():
    """Signing stays offline and by hand: the helper imports nothing that loads a private key or goes online,
    and never asks for anything."""
    tree = ast.parse(TOOL.read_text(encoding="utf-8"))
    imported = {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    imported |= {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported <= {"__future__", "argparse", "codecs", "hashlib", "hmac", "os", "re", "subprocess", "sys",
                        "zipfile", "pathlib", "folio_exchange"}, imported
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
        {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not {n for n in names if "private" in n.lower() or n in ("input", "getpass", "load_pem_private_key")}
