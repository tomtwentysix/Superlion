"""Compatibility tools in Steam's compatibilitytools.d, installed from upstream releases.

Superlion writes a ".superlion" file into each tool it installs, holding the source's
name and the release tag on two lines. Proton builds installed by other means are
recognised by their "version" file, which holds "<unix time> <release tag>".
"""

import hashlib
import shutil
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from . import vdf
from .steam_settings import COMPAT_PATH, config_vdf_path

GITHUB = "https://api.github.com/repos/{}/releases"
COMMITS_URL = "https://api.github.com/repos/{}/commits"
CODEBERG = "https://codeberg.org/api/v1/repos/{}/releases"
MARKER = ".superlion"
TIMEOUT = 20
CHUNK = 1 << 20
RELEASES_SHOWN = 15
CACHE_SECONDS = 1800
V3_FLAGS = {"avx2", "bmi1", "bmi2", "f16c", "fma", "movbe", "xsave"}


@dataclass(frozen=True)
class Source:
    name: str
    repo: str
    tag_prefix: str
    description: str
    assets: tuple  # Archive names, formatted with tag, variant and version (the tag without its "v").
    variants: tuple = ("",)
    api: str = GITHUB
    # Whether the version file of a build installed by other means names its release tag.
    by_version_file: bool = True
    pinned: tuple = ()  # (tag, sha256) for releases that publish no checksum.
    # Follow the newest commit of the default branch instead of releases. The tag is its hash.
    commits: bool = False
    # For a script that ships without Steam's manifests: the folder to install it as, and the
    # internal name, display name and command line to write into them.
    script: tuple = ()
    requires: tuple = ()  # Commands it needs at run time.

    def archive_names(self, tag, variant):
        if self.pinned and tag not in dict(self.pinned):
            return []
        return [a.format(tag=tag, variant=variant, version=tag.removeprefix("v")) for a in self.assets]

    def version(self, tag):
        """The tag as shown to the user, such as "GE-Proton11-11" or "Proton-CachyOS 11.0-20261014"."""
        if self.commits:
            return f"{self.name} {tag[:7]}"
        if tag.startswith(self.name):
            return tag
        return f"{self.name} {tag.removeprefix(self.tag_prefix).removesuffix('-slr')}"

    def variant_of(self, folder_name):
        return next((v for v in self.variants if v and folder_name.endswith(v)), self.variants[-1])

    def missing(self):
        return [c for c in self.requires if not shutil.which(c)]

    def default_variant(self):
        if "x86_64_v3" in self.variants and _cpu_has_v3():
            return "x86_64_v3"
        return self.variants[-1]


SOURCES = [
    Source(
        "GE-Proton", "GloriousEggroll/proton-ge-custom", "GE-Proton",
        "Valve's Proton with extra fixes and media codecs, by GloriousEggroll",
        ("{tag}-x86_64.tar.gz", "{tag}.tar.gz"),  # Older releases have no architecture.
    ),
    Source(
        "Proton-CachyOS", "CachyOS/proton-cachyos", "cachyos-",
        "Proton tuned for performance, with fixes from the CachyOS project",
        ("proton-{tag}-{variant}.tar.xz",), variants=("x86_64_v3", "x86_64"),
    ),
    Source(
        "DW-Proton", "dawn-winery/dwproton-mirror", "dwproton-",
        "Proton with extra game fixes, by Dawn Winery",
        ("{tag}-x86_64.tar.xz",),
    ),
    Source(
        "Proton-Wineland", "nanomatters/proton-cachyos", "wineland-",
        "Proton-CachyOS with native Wayland turned on and fixes for windows and graphics",
        ("proton-{tag}-{variant}.tar.xz",), variants=("x86_64_v3", "x86_64"),
    ),
    Source(
        "Proton-EM", "BananaWorks07/Proton", "EM-",
        "Experimental Proton with FSR 4 upscaling, HDR and Wine Wayland improvements",
        ("proton-{tag}.tar.xz",),
    ),
    Source(
        "Luxtorpeda", "luxtorpeda/luxtorpeda", "v",
        "Runs supported games with native Linux engines instead of Proton",
        ("luxtorpeda-{tag}.tar.xz",), api=CODEBERG, by_version_file=False,
    ),
    Source(
        "Proton-RTSP", "SpookySkeletons/proton-rtsp", "proton-rtsp-",
        "Proton Experimental with media playback fixes, for VRChat video streams",
        ("{tag}.tar.gz",), by_version_file=False,
    ),
    Source(
        "Rosemary", "microlift/rosemary", "v",
        "Runs macOS games on Linux",
        ("rosemary-steam-tool-{version}-x86_64.tar.gz",), by_version_file=False,
    ),
    Source(
        "WE-Proton", "SHORiN-KiWATA/we-proton", "we-proton-",
        "GE-Proton with fixes for Tencent WeGame and games without kernel anti-cheat",
        ("{tag}.tar.xz",),
    ),
    Source(
        "Proton-Anime", "MrLGamer/proton-anime", "Anime-Proton",
        "GE-Proton with fixes for anime gacha games and their launchers",
        ("{tag}.tar.gz",),
    ),
    Source(
        "Proton-HEVC", "changeforan/zzz-cloud-hevc", "Proton-HEVC",
        "Experimental Proton with hardware HEVC decoding, for cloud gaming clients",
        ("{tag}.tar.gz",),
    ),
    Source(
        "Boxtron", "dreamer/boxtron", "v",
        "Runs DOS games with the native DOSBox",
        ("boxtron.tar.xz",), by_version_file=False,
        pinned=(("v0.5.4", "7988396536cfe16e886e7d12d73b9fe7aa92b70d216282f5c8e40cb001d5c979"),),
    ),
    Source(
        "Roberta", "dreamer/roberta", "v",
        "Runs adventure games with the native ScummVM",
        ("roberta.tar.xz",), by_version_file=False,
        pinned=(("v0.1.0", "a1b2177004ee4bc3ee1c0d5c274d7cce1682dd8bf6c3a50602a4825c811f32ce"),),
    ),
    Source(
        "Steam Tinker Launch", "sonic2kk/steamtinkerlaunch", "",
        "Sets up mods, tools and options for each game from a window shown before it starts",
        ("steamtinkerlaunch-{tag}.tar.gz",), by_version_file=False, commits=True,
        # The names steamtinkerlaunch's own "compat add" writes, so games already set to it keep it.
        script=("SteamTinkerLaunch", "Proton-stl", "Steam Tinker Launch", "steamtinkerlaunch"),
        requires=("git", "pgrep", "pidof", "pkill", "tar", "unzip", "wget", "xdotool", "xprop", "xrandr",
                  "xwininfo", "xxd", "yad"),
    ),
]


@dataclass
class Release:
    tag: str
    published: str  # ISO 8601
    assets: dict  # name: {"url", "size", "digest"}

    def archive(self, source, variant):
        return next((self.assets[n] | {"name": n} for n in source.archive_names(self.tag, variant)
                     if n in self.assets), None)


@dataclass
class Build:
    path: Path
    name: str  # Internal name written to CompatToolMapping.
    label: str
    tag: str  # "" when the folder has neither file, as with SteamTinkerLaunch.
    source: Source | None
    variant: str

    @property
    def rolling(self):
        """Whether the folder keeps one name across versions, as ProtonPlus's "Latest" builds do."""
        # A versioned folder can hold a version file naming a different tag, such as
        # GE-Proton9-20 holding GE-Proton9-19-3-gec2fa8a9, so its name having a version decides.
        return bool(self.tag) and self.tag not in self.path.name and not any(c.isdigit() for c in self.path.name)


class Cancelled(Exception):
    pass


def _cpu_has_v3():
    try:
        text = Path("/proc/cpuinfo").read_text()
    except OSError:
        return False
    line = next((l for l in text.splitlines() if l.startswith("flags")), "")
    return V3_FLAGS <= set(line.split())


def tools_dir(config):
    return config.root / "compatibilitytools.d"


def source_for(tag):
    return next((s for s in SOURCES if s.by_version_file and tag.startswith(s.tag_prefix)), None)


def _identify(folder):
    """(tag, Source or None) of an installed folder."""
    try:
        name, tag = (folder / MARKER).read_text().split("\n")[:2]
        source = next((s for s in SOURCES if s.name == name), None)
        if source and tag:
            return tag, source
    except (OSError, ValueError):
        pass
    try:
        tag = (folder / "version").read_text().split()[-1].removesuffix("+")  # Proton-EM ends its tag with "+".
    except (OSError, IndexError):
        return "", None
    return tag, source_for(tag)


def installed(config):
    builds = []
    for manifest in sorted(tools_dir(config).glob("*/compatibilitytool.vdf")):
        folder = manifest.parent
        try:
            entries = vdf.get_path(vdf.load(manifest), "compatibilitytools", "compat_tools") or {}
        except (OSError, ValueError):
            continue
        name, info = next(iter(entries.items()), (folder.name, {}))
        tag, source = _identify(folder)
        variant = source.variant_of(folder.name) if source else ""
        label = info.get("display_name", name) if isinstance(info, dict) else name
        builds.append(Build(folder, name, label, tag, source, variant))
    return builds


_cache = {}
_cache_lock = threading.Lock()


def releases(source):
    """The newest releases first. Cached for a while, as GitHub allows 60 requests an hour."""
    with _cache_lock:
        cached = _cache.get(source.repo)
        if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
    if source.commits:
        found = _newest_commit(source)
    else:
        found = _releases(source)
    with _cache_lock:
        _cache[source.repo] = (time.monotonic(), found)
    return found


def _newest_commit(source):
    response = requests.get(COMMITS_URL.format(source.repo), params={"per_page": 1},
                            headers={"Accept": "application/vnd.github+json"}, timeout=TIMEOUT)
    response.raise_for_status()
    found = []
    for item in response.json()[:1]:
        sha = item["sha"]
        archive = {"url": f"https://github.com/{source.repo}/archive/{sha}.tar.gz", "size": 0, "digest": None}
        found.append(Release(sha, item["commit"]["committer"]["date"], {source.archive_names(sha, "")[0]: archive}))
    return found


def _releases(source):
    response = requests.get(
        source.api.format(source.repo), params={"per_page": RELEASES_SHOWN + 5, "limit": RELEASES_SHOWN + 5},
        headers={"Accept": "application/vnd.github+json"}, timeout=TIMEOUT,
    )
    response.raise_for_status()
    return [
        Release(
            item["tag_name"], item.get("published_at") or "",
            {a["name"]: {"url": a["browser_download_url"], "size": a.get("size", 0), "digest": a.get("digest")}
             for a in item.get("assets", [])},
        )
        for item in response.json()
        if not item.get("draft") and not item.get("prerelease")
    ][:RELEASES_SHOWN]


def update_for(build, builds, found):
    """The release that updates build, or None.

    A rolling build updates in place. Versioned builds are left alone, so games set to
    them keep working, and only the newest one of each kind offers the new release.
    """
    if not build.source or not found or build.tag == found[0].tag:
        return None
    if not found[0].archive(build.source, build.variant):
        return None
    if build.rolling:
        return found[0]
    order = {r.tag: i for i, r in enumerate(found)}
    siblings = [b for b in builds if b.source == build.source and b.variant == build.variant and not b.rolling]
    if any(b.tag == found[0].tag for b in siblings):
        return None
    newest = min(siblings, key=lambda b: order.get(b.tag, len(order)))
    return found[0] if newest is build else None


def _expected_checksum(source, release, archive):
    """("sha512" or "sha256", hex digest) from a published sha512 file, GitHub's digest or a pinned one.

    None for a commit's archive, which GitHub makes on request and publishes no checksum for.
    """
    if source.commits:
        return None
    name = archive["name"]
    stem = name.removesuffix(".tar.gz").removesuffix(".tar.xz")
    sums = next((release.assets[n] for n in (f"{stem}.sha512sum", f"{name}.sha512sum", f"{name}.sha512")
                 if n in release.assets), None)
    if sums:
        response = requests.get(sums["url"], timeout=TIMEOUT)
        response.raise_for_status()
        return "sha512", response.text.split()[0].lower()
    if archive.get("digest") and ":" in archive["digest"]:
        algorithm, value = archive["digest"].split(":", 1)
        return algorithm, value.lower()
    if pinned := dict(source.pinned).get(release.tag):
        return "sha256", pinned
    raise ValueError("The release has no published checksum")


def install(config, source, release, variant, progress, cancelled, replace=None):
    """Download, check and unpack a release into compatibilitytools.d.

    progress(stage, fraction) is called from this thread with stage "download",
    "check" or "unpack". replace is a rolling Build whose files are swapped for the
    new ones, keeping its folder and manifest so games set to it keep using it.
    Returns the installed folder.
    """
    archive = release.archive(source, variant)
    if archive is None:
        raise ValueError(f"{release.tag} has no build for this computer")
    base = tools_dir(config)
    base.mkdir(parents=True, exist_ok=True)
    algorithm, expected = _expected_checksum(source, release, archive) or ("sha256", None)
    # An install cut short by quitting leaves its work folder behind; only one runs at a time.
    for leftover in base.glob(".superlion-*"):
        shutil.rmtree(leftover, ignore_errors=True)
    with tempfile.TemporaryDirectory(dir=base, prefix=".superlion-") as work:
        work = Path(work)
        download = work / archive["name"]
        digest = hashlib.new(algorithm)
        with requests.get(archive["url"], stream=True, timeout=TIMEOUT) as response:
            response.raise_for_status()
            total = int(response.headers.get("Content-Length") or archive["size"] or 0)
            done = 0
            with open(download, "wb") as fh:
                for chunk in response.iter_content(CHUNK):
                    if cancelled():
                        raise Cancelled()
                    fh.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    progress("download", done / total if total else 0.0)
        progress("check", 1.0)
        if expected and digest.hexdigest() != expected:
            raise ValueError("The download did not match its published checksum")
        progress("unpack", 0.0)
        unpacked = work / "unpacked"
        with tarfile.open(download) as tar:
            tar.extractall(unpacked, filter="data")
        download.unlink()
        folders = [p for p in unpacked.iterdir() if p.is_dir()]
        if source.script and len(folders) == 1:
            folders = [_add_manifests(folders[0], source.script)]
        if len(folders) != 1 or not (folders[0] / "compatibilitytool.vdf").is_file():
            raise ValueError("The download is not a compatibility tool")
        new = folders[0]
        (new / MARKER).write_text(f"{source.name}\n{release.tag}\n")
        if cancelled():
            raise Cancelled()
        if replace is None:
            target = base / new.name
            if target.exists():
                raise FileExistsError(f"{new.name} is already installed")
            new.rename(target)
            return target
        shutil.copy2(replace.path / "compatibilitytool.vdf", new / "compatibilitytool.vdf")
        # A linked build is updated where it lives, which may be another drive.
        target = replace.path.resolve()
        shutil.move(target, work / "old")
        shutil.move(new, target)
        return replace.path


def _add_manifests(folder, script):
    name, internal, display, command = script
    (folder / command).chmod(0o755)
    (folder / "compatibilitytool.vdf").write_text(vdf.dumps({"compatibilitytools": {"compat_tools": {internal: {
        "install_path": ".", "display_name": display, "from_oslist": "windows", "to_oslist": "linux",
    }}}}))
    (folder / "toolmanifest.vdf").write_text(vdf.dumps({"manifest": {
        "commandline": f"/{command} run", "commandline_waitforexitandrun": f"/{command} waitforexitandrun",
    }}))
    return folder.rename(folder.with_name(name))


def remove(build):
    # A linked build only loses its link; the folder it points to is the user's own.
    if build.path.is_symlink():
        build.path.unlink()
    else:
        shutil.rmtree(build.path)


def games_using(config, build):
    """App IDs that Steam is set to run with build."""
    try:
        mapping = vdf.get_path(vdf.load(config_vdf_path(config.steam_root)), *COMPAT_PATH) or {}
    except (OSError, ValueError):
        return []
    return [int(a) for a, e in mapping.items()
            if a.isdigit() and int(a) and isinstance(e, dict) and e.get("name") == build.name]
