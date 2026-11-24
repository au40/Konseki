"""Build a Konseki release: the app, the Firefox extension, and the Anki add-on.

    python tools/release.py 1.2.0 --dry-run   # rehearse: build what's in git now
    python tools/release.py 1.2.0             # the real thing, from tag v1.2.0

Everything is built from a clean checkout in a temp folder, never from this
working tree, so nothing that git doesn't track (tracker.db, dev-data/, stray
__pycache__) can leak into a release, and the same tag always builds the same
thing. The app is built in a fresh venv holding only requirements-lock.txt, not
whatever happens to be installed in the system Python.

--dry-run builds the state of git right now - committed files plus any staged or
modified tracked files - so you can rehearse before tagging. It skips signing and
the GitHub release, and packs the extension unsigned. Untracked files are NOT
included; `git add` a new file to rehearse with it.

The real run, in order:
  1. checks the tag v<version> exists here AND on GitHub, at the same commit,
     and that src/version.py and ext/manifest.json both say <version>
  2. clean checkout of the tag -> fresh venv -> pytest + tests/verify_*.js
  3. PyInstaller -> Konseki.exe
  4. web-ext lint, then web-ext sign --channel unlisted (Mozilla signs it,
     usually within minutes; the .xpi is ours to host)
  5. packs the Anki add-on as a .ankiaddon
  6. SHA256SUMS.txt, and adds this version to updates.json (the file the
     extension's update_url points at)
  7. creates a DRAFT GitHub release with all of it, for you to look over

It never commits, tags or pushes. Output lands in dist/v<version>/.

Signing needs AMO API credentials (addons.mozilla.org -> Developer Hub ->
Manage API Keys) in WEB_EXT_API_KEY and WEB_EXT_API_SECRET. AMO never signs one
version twice, so a signed .xpi already in dist/v<version>/ is reused rather
than re-signed - which is also how to recover if signing timed out: download the
.xpi from the Developer Hub, drop it there under the expected name, re-run.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO     = Path(__file__).resolve().parents[1]
GH_REPO  = "au40/Konseki"
EXT_ID   = "konseki-sync@immersion-tracker"
EXE_NAME = "Konseki.exe"
LOCK     = "requirements-lock.txt"


def xpi_name(v):   return f"konseki_sync-{v}.xpi"
def anki_name(v):  return f"konseki_anki-{v}.ankiaddon"


# --- small helpers ----------------------------------------------------------

def step(msg):
    print(f"\n=== {msg}", flush=True)


def fail(msg):
    sys.exit(f"\nrelease: {msg}")


def tool(name, hint=""):
    # shutil.which resolves PATHEXT, so npm's .cmd shims (web-ext) run too.
    path = shutil.which(name)
    if not path:
        fail(f"'{name}' isn't on PATH. {hint}".strip())
    return path


def run(cmd, **kw):
    print("$ " + " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def capture(cmd, **kw):
    # UTF-8 explicitly: the console code page can be cp932 (Japanese Windows),
    # and ext/manifest.json has Japanese in it.
    r = subprocess.run([str(c) for c in cmd], check=True, capture_output=True,
                       encoding="utf-8", errors="replace", **kw)
    return r.stdout.strip()


def git(*args):
    return capture(["git", "-C", REPO, *args])


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def version_key(v):
    return tuple(int(p) for p in v.split("."))


# --- preflight --------------------------------------------------------------

def resolve_ref(version, dry_run):
    """The commit to build, and a label for it."""
    if dry_run:
        # A commit object of the working tree's tracked files, made without
        # touching the tree or the stash list. Empty when nothing's modified.
        sha = git("stash", "create") or git("rev-parse", "HEAD")
        untracked = git("ls-files", "--others", "--exclude-standard",
                        "--", "src", "ext", "anki", "tools", "tests", "Konseki.spec")
        if untracked:
            print("Not included (untracked - `git add` them to rehearse with them):")
            for line in untracked.splitlines():
                print(f"  {line}")
        return sha, "working tree (dry run)"

    tag = f"v{version}"
    try:
        local = git("rev-parse", "--verify", "-q", f"refs/tags/{tag}^{{commit}}")
    except subprocess.CalledProcessError:
        fail(f"tag {tag} doesn't exist. Commit, then:\n"
             f"    git tag {tag}\n    git push origin {tag}\n"
             f"(or rehearse first with --dry-run)")
    remote = git("ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    if not remote:
        fail(f"tag {tag} isn't on GitHub yet:  git push origin {tag}")
    # An annotated tag lists twice; the ^{} line is the commit it points at.
    lines = dict(reversed(l.split("\t")) for l in remote.splitlines())
    remote_commit = lines.get(f"refs/tags/{tag}^{{}}") or lines.get(f"refs/tags/{tag}")
    if remote_commit != local:
        fail(f"tag {tag} points at {local[:9]} here but {remote_commit[:9]} on GitHub.")
    return local, f"tag {tag} ({local[:9]})"


def check_versions(ref, version):
    py = git("show", f"{ref}:src/version.py")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', py)
    app_v = m.group(1) if m else None
    ext_v = json.loads(git("show", f"{ref}:ext/manifest.json")).get("version")
    if app_v != version or ext_v != version:
        fail(f"version mismatch: asked for {version}, but src/version.py says "
             f"{app_v} and ext/manifest.json says {ext_v}. Bump both, commit, re-tag.")


def check_release_absent(gh, version):
    r = subprocess.run([gh, "release", "view", f"v{version}", "--repo", GH_REPO],
                       capture_output=True, encoding="utf-8", errors="replace")
    if r.returncode == 0:
        fail(f"GitHub already has a release for v{version}. Delete the draft on "
             f"GitHub first if you mean to rebuild it.")


# --- build steps ------------------------------------------------------------

def make_venv(tmp, wt, out):
    venv = tmp / "venv"
    run([sys.executable, "-m", "venv", venv])
    py = venv / "Scripts" / "python.exe"
    if not py.exists():                         # non-Windows layout
        py = venv / "bin" / "python"
    pip = [py, "-m", "pip", "--disable-pip-version-check", "install", "-q"]

    if (wt / LOCK).exists():
        run([*pip, "-r", wt / LOCK])
    else:
        print(f"No {LOCK} at this commit - installing unpinned, and writing one.")
        run([*pip, "-r", wt / "requirements.txt", "pyinstaller"])

    # The exact build environment, before the test runner joins it. --all keeps
    # setuptools (PyInstaller hooks can lean on it); pip itself isn't pinned.
    frozen = capture([py, "-m", "pip", "freeze", "--all"]).splitlines()
    frozen = [l for l in frozen if not l.lower().startswith("pip==")]
    (out / LOCK).write_text("\n".join(frozen) + "\n", encoding="utf-8")

    run([*pip, "-r", wt / "requirements-dev.txt"])
    return py


def run_tests(py, wt, tmp):
    env = dict(os.environ)
    # conftest.py already isolates the DB; this is belt and braces.
    env["IMMERSION_TRACKER_DATA_DIR"] = str(tmp / "test-data")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for k in ("UI_SRC", "EXT_SRC"):             # verify scripts must read THIS checkout
        env.pop(k, None)
    run([py, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"], cwd=wt, env=env)
    node = tool("node")
    for script in sorted((wt / "tests").glob("verify_*.js")):
        run([node, script], cwd=wt, env=env)


def build_exe(py, wt, tmp, out):
    run([py, "-m", "PyInstaller", "--noconfirm", "--clean",
         "--distpath", tmp / "pyi-dist", "--workpath", tmp / "pyi-build",
         "Konseki.spec"], cwd=wt)
    shutil.copy2(tmp / "pyi-dist" / EXE_NAME, out / EXE_NAME)
    return out / EXE_NAME


def build_ext(web_ext, wt, tmp, out, version, sign):
    src = wt / "ext"
    run([web_ext, "lint", "--source-dir", src, "--self-hosted"])

    if not sign:
        run([web_ext, "build", "--source-dir", src,
             "--artifacts-dir", tmp / "ext", "--overwrite-dest"])
        built = next((tmp / "ext").glob("*.zip"))
        dest = out / f"konseki_sync-{version}-unsigned.zip"
        shutil.copy2(built, dest)
        return dest

    dest = out / xpi_name(version)
    if dest.exists():
        print(f"Reusing the already-signed {dest.name} (AMO won't sign {version} twice).")
        return dest
    for k in ("WEB_EXT_API_KEY", "WEB_EXT_API_SECRET"):
        if not os.environ.get(k):
            fail(f"{k} isn't set. Get API credentials from addons.mozilla.org -> "
                 f"Developer Hub -> Manage API Keys.")
    # Credentials ride in the environment, which web-ext reads itself - never
    # on the command line, where they'd be echoed above.
    run([web_ext, "sign", "--source-dir", src, "--channel", "unlisted",
         "--artifacts-dir", tmp / "signed"])
    signed = list((tmp / "signed").glob("*.xpi"))
    if not signed:
        fail("web-ext sign finished but left no .xpi. If it timed out waiting for "
             "review, download the signed file from the Developer Hub, save it as "
             f"{dest}, and re-run.")
    shutil.copy2(signed[0], dest)
    return dest


def build_anki(wt, out, version):
    """A .ankiaddon is a zip of the add-on folder's CONTENTS (no top folder).

    meta.json is Anki-owned and holds the user's config, so it never ships;
    user_files/ ships empty, and Anki keeps the installed one across updates.
    """
    src = wt / "anki" / "konseki_anki"
    dest = out / anki_name(version)
    manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
    manifest["human_version"] = version
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(src.rglob("*")):
            rel = path.relative_to(src)
            if (path.is_dir() or "__pycache__" in rel.parts or path.suffix == ".pyc"
                    or rel.as_posix() == "meta.json"
                    or (rel.parts[0] == "user_files" and rel.name != ".gitkeep")):
                continue
            if rel.as_posix() == "manifest.json":
                z.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
            else:
                z.write(path, rel.as_posix())
    return dest


def write_checksums(out, assets):
    lines = [f"{sha256(a)}  {a.name}" for a in assets]
    (out / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out / "SHA256SUMS.txt"


def add_update_entry(version, xpi):
    """Point installed copies of the extension at this release's .xpi.

    Written to THIS working tree for you to commit - after the release is
    published, since a draft's assets aren't downloadable yet.
    """
    path = REPO / "updates.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    updates = data.setdefault("addons", {}).setdefault(EXT_ID, {}).setdefault("updates", [])
    updates[:] = [u for u in updates if u.get("version") != version]
    updates.append({
        "version": version,
        "update_link": f"https://github.com/{GH_REPO}/releases/download/v{version}/{xpi.name}",
        "update_hash": f"sha256:{sha256(xpi)}",
    })
    updates.sort(key=lambda u: version_key(u["version"]))
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def write_notes(out, version):
    notes = f"""## Install

**Konseki (Windows app)** — download `{EXE_NAME}` and run it. It isn't code-signed, so
Windows SmartScreen may say "Windows protected your PC": click **More info → Run anyway**.
Your data lives in `%USERPROFILE%\\immersion-tracker\\`.

**Konseki Sync (Firefox extension)** — download `{xpi_name(version)}`, then in Firefox open
`about:addons`, click the gear, and choose **Install Add-on From File…**. It's signed by
Mozilla and keeps itself up to date from here.

**Anki add-on (optional)** — download `{anki_name(version)}`, then in Anki choose
**Tools → Add-ons → Install from file…**.

The app and the extension share a version number; use matching versions.

## What's changed

- TODO

SHA-256 checksums are in `SHA256SUMS.txt`.
"""
    path = out / "RELEASE_NOTES.md"
    path.write_text(notes, encoding="utf-8")
    return path


# --- main -------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("version", help="e.g. 1.2.0 (no leading v)")
    ap.add_argument("--dry-run", action="store_true",
                    help="build the current git state; no signing, no GitHub release")
    args = ap.parse_args()
    version, dry = args.version, args.dry_run

    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        fail(f"version must look like 1.2.0, got {version!r}")

    step("Preflight")
    tool("git")
    tool("node", "Install Node.js - the JS tests and web-ext need it.")
    web_ext = tool("web-ext", "Install it with:  npm install -g web-ext")
    gh = None if dry else tool("gh", "Install the GitHub CLI and run `gh auth login`.")
    ref, label = resolve_ref(version, dry)
    check_versions(ref, version)
    if gh:
        check_release_absent(gh, version)
    print(f"Building {version} from {label} with Python {sys.version.split()[0]}")

    out = REPO / "dist" / (f"v{version}-dryrun" if dry else f"v{version}")
    out.mkdir(parents=True, exist_ok=True)
    keep = xpi_name(version)                    # a signed .xpi is irreplaceable
    for old in out.iterdir():
        if old.name != keep:
            shutil.rmtree(old) if old.is_dir() else old.unlink()

    tmp = Path(tempfile.mkdtemp(prefix="konseki-release-"))
    wt = tmp / "src"
    try:
        step("Clean checkout")
        run(["git", "-C", REPO, "worktree", "add", "--detach", wt, ref])

        step("Fresh venv")
        py = make_venv(tmp, wt, out)

        step("Tests")
        run_tests(py, wt, tmp)

        step("App (PyInstaller)")
        exe = build_exe(py, wt, tmp, out)

        step("Firefox extension")
        ext = build_ext(web_ext, wt, tmp, out, version, sign=not dry)

        step("Anki add-on")
        anki = build_anki(wt, out, version)

        step("Checksums")
        assets = [exe, ext, anki]
        sums = write_checksums(out, assets)
        notes = write_notes(out, version)
        print(sums.read_text(encoding="utf-8"), end="")

        if not dry:
            add_update_entry(version, ext)
            step("Draft GitHub release")
            run([gh, "release", "create", f"v{version}", *assets, sums,
                 "--repo", GH_REPO, "--draft", "--verify-tag",
                 "--title", f"Konseki {version}", "--notes-file", notes])
    finally:
        subprocess.run(["git", "-C", REPO, "worktree", "remove", "--force", wt],
                       capture_output=True)
        subprocess.run(["git", "-C", REPO, "worktree", "prune"], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)

    if not (REPO / LOCK).exists() or (REPO / LOCK).read_bytes() != (out / LOCK).read_bytes():
        print(f"\nNote: the build used different pins than the repo's {LOCK}.\n"
              f"  Copy {out / LOCK} to the repo root and commit it to pin the next build.")

    smoke = (f'$env:IMMERSION_TRACKER_DATA_DIR = "$env:TEMP\\konseki-smoke"; '
             f'& "{out / EXE_NAME}"')
    step("Done" if not dry else "Dry run done")
    print(f"Output: {out}")
    print("\nSmoke-test the exe as a first-time user (quit your running Konseki first -")
    print("both would answer the extension on the same port):")
    print(f"    {smoke}")
    if dry:
        print("\nTo load the unsigned extension: about:debugging -> This Firefox -> "
              "Load Temporary Add-on.")
    else:
        print(f"""
Next:
  1. Fill in "What's changed" on the draft, then publish it:
       https://github.com/{GH_REPO}/releases
  2. AFTER publishing, commit and push updates.json - that's what tells installed
     copies of the extension about {version}. Pushed before the release is public,
     Firefox would try to fetch an .xpi it can't download yet.""")


if __name__ == "__main__":
    main()
