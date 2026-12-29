#!/usr/bin/env python3
"""Generic BeamNG.drive v0.41 map compatibility toolkit."""
from __future__ import annotations

import argparse
import collections
import contextlib
import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import numpy as np
from PIL import Image

STATE = ".mapfix-state.json"
LEGACY_LEVELS = ("Industrial", "small_island", "east_coast_usa", "GridMap", "Utah", "west_coast_usa")
IMAGE_EXTS = (".dds", ".png", ".jpg", ".jpeg", ".tga", ".bmp", ".tif", ".tiff")
MESH_EXTS = (".dae", ".cdae", ".dts", ".gltf", ".glb")
KINDS = ("foliage_tree", "foliage_ground", "cutout", "blend", "opaque", "skip")
TEXTURE_PROPS = {
    "diffusemap", "normalmap", "specularmap", "detailmap", "macromap", "colormap",
    "overlaymap", "opacitymap", "detailnormalmap", "basecolormap", "roughnessmap",
    "metallicmap", "ambientocclusionmap", "aomap", "emissivemap", "detailcolormap",
    "detailopacitymap", "detailroughnessmap", "basetex", "detailtex", "cubeface",
    "reflectivitymap", "alphamap", "texture", "texturefile", "macrotexture",
    "detailtexture", "specularmap", "clearcoatmap", "parallaxmap", "heightmap",
    "translucencymap", "subsurfacemap", "detailmetallicmap", "opacitydetailmap",
    "basetexture", "colortexture", "normaltexture",
}
MESH_PROPS = {"shapefile", "shapename", "meshfile"}
ROOTS = {"levels", "art", "core", "vehicles", "environments", "shaders", "ui", "settings", "assets", "common"}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_within(child, parent):
    child, parent = Path(child).resolve(), Path(parent).resolve()
    return child == parent or parent in child.parents


def safe_rel(name):
    n = name.replace("\\", "/")
    if n.startswith("/") or re.match(r"^[A-Za-z]:", n) or ".." in n.split("/"):
        raise ValueError(f"Unsafe archive or file path: {name!r}")
    n = posixpath.normpath(n)
    if n in ("", "."):
        return ""
    return n


def decode(data):
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def extract_zip(src, dest):
    order = []
    seen = set()
    with zipfile.ZipFile(src) as z:
        infos = z.infolist()
        names = [safe_rel(i.filename) for i in infos]
        prefix = ""
        tops = {n.split("/")[0] for n in names if n}
        if not any(n.lower().startswith("levels/") for n in names):
            wrappers = {
                n.split("/")[0] for n in names
                if len(n.split("/")) > 2 and n.split("/")[1].lower() == "levels"
            }
            if len(wrappers) == 1:
                w = next(iter(wrappers))
                if tops <= {w, "__MACOSX"}:
                    prefix = w + "/"
        for info, n in zip(infos, names):
            if prefix:
                if not n.startswith(prefix):
                    continue
                n = n[len(prefix):]
            if not n:
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"Symbolic links are not supported: {info.filename}")
            if n == STATE or n.startswith("__MACOSX/"):
                continue
            target = dest / n
            if not is_within(target, dest):
                raise ValueError(f"Unsafe archive path: {info.filename}")
            if info.is_dir() or info.filename.endswith("\\"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            if n.lower() in seen:
                raise ValueError(f"Duplicate archive entry: {n}")
            seen.add(n.lower())
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as r, open(target, "wb") as w:
                shutil.copyfileobj(r, w, 1024 * 1024)
            order.append(n)
    (dest / STATE).write_text(json.dumps({"order": order, "source_sha256": sha256(src)}), encoding="utf-8")


def copy_folder(src, dest):
    for dp, dn, fn in os.walk(src, followlinks=False):
        rel = Path(dp).relative_to(src)
        (dest / rel).mkdir(parents=True, exist_ok=True)
        for name in dn + fn:
            p = Path(dp) / name
            if p.is_symlink():
                raise ValueError(f"Symbolic links are not supported: {rel / name}")
        for name in fn:
            shutil.copy2(Path(dp) / name, dest / rel / name)


def levels_in(root):
    p = root / "levels"
    if not p.is_dir():
        matches = [x for x in root.iterdir() if x.is_dir() and x.name.lower() == "levels"]
        if not matches:
            return []
        p = matches[0]
    return sorted(x.name for x in p.iterdir() if x.is_dir())


def choose_level(root, requested):
    available = levels_in(root)
    if requested:
        for name in available:
            if name.lower() == requested.lower():
                levels_dir = next(x.name for x in root.iterdir() if x.is_dir() and x.name.lower() == "levels")
                return levels_dir + "/" + name, name
        raise ValueError(f"Level {requested!r} not found. Available levels: {', '.join(available) or '(none)'}")
    if len(available) != 1:
        raise ValueError(
            "Use --level to select a level. Available levels: " + (", ".join(available) or "(none; input must be a mod root containing levels/)")
        )
    return choose_level(root, available[0])


# TorqueScript parsing. Masking preserves character offsets.
TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/')
DECL = re.compile(r"(?<![\w%.$])(singleton|datablock|new)\s+(\w+)\s*\(([^()]*)\)\s*\{", re.I)
ASSIGN_CS = re.compile(
    r'(?<![\w%.$])([A-Za-z_]\w*(?:\s*\[\s*\d+\s*\])?)\s*=\s*'
    r'("(?:\\.|[^"\\])*"|[^;\r\n{}"]*?)\s*;'
)
ASSIGN_JSON = re.compile(r'("(?:\\.|[^"\\])*")\s*:\s*("(?:\\.|[^"\\])*")')


def blank(s):
    return "".join(c if c in "\r\n" else " " for c in s)


def mask_cs(text, strings=False):
    def repl(m):
        s = m.group()
        if s.startswith('"') and not strings:
            return s
        return blank(s)
    return TOKEN.sub(repl, text)


def norm_key(k):
    return re.sub(r"\s+", "", k)


def base_key(k):
    return norm_key(k).split("[")[0].lower()


def truth(v):
    return v is not None and str(v).strip().lower() in ("1", "true", "yes")


def number(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


class Block:
    def __init__(self, kind, cls, args, start, body_start, body_end, end, text):
        self.kind, self.cls = kind, cls
        self.args = args.strip()
        self.name = self.args.split(":")[0].strip()
        self.start, self.body_start, self.body_end, self.end = start, body_start, body_end, end
        self.text = text
        self.props = {}
        for a in assignments_cs(text):
            if body_start <= a[0] < body_end:
                self.props[a[2]] = a[3]


_parse_cache = {}


def assignments_cs(text):
    key = ("a", text)
    if key in _parse_cache:
        return _parse_cache[key]
    clean = mask_cs(text, False)
    structural = mask_cs(text, True)
    out = []
    for m in ASSIGN_CS.finditer(clean):
        if structural[m.start():m.start() + 1] != clean[m.start():m.start() + 1]:
            continue
        raw = m.group(2)
        if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
            start, end = m.start(2) + 1, m.end(2) - 1
        else:
            start, end = m.start(2), m.end(2)
        out.append((m.start(), (start, end), norm_key(m.group(1)), clean[start:end].strip()))
    if len(_parse_cache) > 300:
        _parse_cache.clear()
    _parse_cache[key] = out
    return out


def parse_blocks(text):
    key = ("b", text)
    if key in _parse_cache:
        return _parse_cache[key]
    structural = mask_cs(text, True)
    out = []
    pos = 0
    while True:
        m = DECL.search(structural, pos)
        if not m:
            break
        depth = 1
        i = m.end()
        while i < len(structural) and depth:
            if structural[i] == "{":
                depth += 1
            elif structural[i] == "}":
                depth -= 1
            i += 1
        if depth:
            break
        body_end = i - 1
        end = i
        while end < len(text) and text[end] in " \t":
            end += 1
        if end < len(text) and text[end] == ";":
            end += 1
        else:
            end = i
        if text[end:end + 2] == "\r\n":
            end += 2
        elif text[end:end + 1] == "\n":
            end += 1
        out.append(Block(m.group(1), m.group(2), text[m.start(3):m.end(3)], m.start(), m.end(), body_end, end, text))
        pos = i
    if len(_parse_cache) > 300:
        _parse_cache.clear()
    _parse_cache[key] = out
    return out


def apply_edits(text, edits):
    edits = sorted(edits, key=lambda e: e[0])
    last = -1
    out = []
    pos = 0
    for start, end, value in edits:
        if start < last or start < pos:
            raise ValueError("Overlapping edits")
        out.append(text[pos:start])
        out.append(value)
        pos = end
        last = end
    out.append(text[pos:])
    return "".join(out)


def dds_info(path):
    with open(path, "rb") as f:
        h = f.read(148)
    if len(h) < 128 or h[:4] != b"DDS ":
        return None
    height, width = struct.unpack_from("<II", h, 12)
    flags, fourcc, bits, rm, gm, bm, am = struct.unpack_from("<I4sIIIII", h, 80)
    # Uncompressed 32-bit RGB with alpha, commonly BGRA (flags 0x41).
    unsupported = bool(flags & 0x40 and flags & 0x1 and not flags & 0x4 and bits == 32)
    return {
        "width": width, "height": height, "flags": flags, "bits": bits,
        "fourcc": fourcc.decode("ascii", "replace"), "unsupported": unsupported,
    }


def mesh_candidates(p):
    stem, ext = posixpath.splitext(p)
    if ext.lower() == ".dae":
        return [p, stem + ".cdae"]
    return [p]


def is_power(n):
    return n >= 16 and (n & (n - 1)) == 0


def nearest_power(n):
    if n <= 16:
        return 16
    lo = 1 << (n.bit_length() - 1)
    hi = lo if lo == n else lo * 2
    return lo if n - lo < hi - n else hi


def words(s):
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    return set(re.findall(r"[a-z]+", s.lower()))


def fuse_json(text):
    """Read a standard JSON document or BeamNG's whitespace-separated JSON objects."""
    dec = json.JSONDecoder()
    text = text.lstrip("\ufeff")
    i, count = 0, 0
    while i < len(text):
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            break
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = len(text) if j < 0 else j + 1
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise ValueError("Unterminated comment")
            i = j + 2
            continue
        _, i = dec.raw_decode(text, i)
        count += 1
    return count


class GameAssets:
    """Optional index of a local BeamNG installation, used only for verification."""
    def __init__(self, root):
        root = Path(root)
        if not root.is_dir():
            raise ValueError(f"Game directory not found: {root}")
        self.files = set()
        for folder in ("art", "levels", "core", "vehicles", "environments", "shaders"):
            p = root / folder
            if p.is_dir():
                for dp, _, fn in os.walk(p):
                    for f in fn:
                        self.files.add((Path(dp) / f).relative_to(root).as_posix().lower())
        content = root / "content"
        if content.is_dir():
            for zpath in content.rglob("*.zip"):
                try:
                    with zipfile.ZipFile(zpath) as z:
                        self.files.update(n.replace("\\", "/").lower() for n in z.namelist())
                except zipfile.BadZipFile:
                    print(f"Warning: cannot read game archive {zpath.name}", file=sys.stderr)

    def has(self, value):
        v = value.replace("\\", "/").lstrip("/").lower()
        for e in ("",) + IMAGE_EXTS:
            if v + e in self.files:
                return True
        return any(p in self.files for p in mesh_candidates(v))


class MapData:
    def __init__(self, root, args):
        self.root = Path(root)
        self.args = args
        self.prefix, self.level = choose_level(self.root, args.level)
        sp = self.root / STATE
        self.state = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
        for k in ("aliases", "generated"):
            self.state.setdefault(k, {})
        self.legacy = {x.lower() for x in LEGACY_LEVELS}
        self.legacy.update(x.lower() for x in (getattr(args, "legacy_level", None) or []))
        self.legacy.discard(self.level.lower())
        self.mapping = {}
        mp = getattr(args, "mapping", None)
        if mp:
            data = json.loads(Path(mp).read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
                raise ValueError("--mapping must be a JSON object of old-reference: new-file strings")
            self.mapping = {self.key(k): v for k, v in data.items()}
        game = getattr(args, "game_dir", None)
        self.game = GameAssets(game) if game else None
        self.changes = []
        self.warnings = []
        self.image_cache = {}
        self.reindex()

    @staticmethod
    def key(v):
        return v.strip().replace("\\", "/").lstrip("/").lower()

    def reindex(self):
        self.files = {}
        self.names = collections.defaultdict(list)
        for dp, dn, fn in os.walk(self.root):
            dn.sort()
            for f in sorted(fn):
                rel = (Path(dp) / f).relative_to(self.root).as_posix()
                if rel == STATE:
                    continue
                self.files[rel.lower()] = rel
                self.names[f.lower()].append(rel)
        self._text = {}

    def save_state(self):
        (self.root / STATE).write_text(json.dumps(self.state, indent=2), encoding="utf-8")

    def level_files(self):
        p = self.prefix.lower() + "/"
        return sorted(v for k, v in self.files.items() if k.startswith(p))

    def read(self, rel):
        if rel not in self._text:
            self._text[rel] = decode((self.root / rel).read_bytes())
        return self._text[rel][0]

    def write(self, rel, text):
        enc = self._text.get(rel, (None, "utf-8"))[1]
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding=enc, newline="") as f:
            f.write(text)
        self._text[rel] = (text, enc)
        if rel.lower() not in self.files:
            self.files[rel.lower()] = rel
            self.names[posixpath.basename(rel).lower()].append(rel)

    def log(self, action, **kw):
        self.changes.append(dict(action=action, **kw))

    def warn(self, message):
        if message not in self.warnings:
            self.warnings.append(message)

    def find(self, path, kind="texture", follow_alias=True):
        path = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
        if path == ".." or path.startswith("../"):
            return None
        low = path.lower()
        exts = ("",) + (IMAGE_EXTS if kind == "texture" else MESH_EXTS)
        stem, ext = posixpath.splitext(low)
        if ext in IMAGE_EXTS:
            candidates = [low] + [stem + e for e in IMAGE_EXTS if e != ext]
        elif ext in MESH_EXTS:
            candidates = [low]
        else:
            candidates = [low + e for e in exts]
        for k in candidates:
            if follow_alias and k in self.state["aliases"]:
                target = self.state["aliases"][k]
                if target.lower() in self.files:
                    return self.files[target.lower()]
            if k in self.files:
                return self.files[k]
            if kind == "mesh":
                for c in mesh_candidates(k)[1:]:
                    if c in self.files:
                        return self.files[c]
        return None

    def basename_matches(self, value, kind):
        base = posixpath.basename(value.replace("\\", "/"))
        if not base:
            return []
        low = base.lower()
        known = posixpath.splitext(low)[1] in IMAGE_EXTS + MESH_EXTS
        names = [low] if known else [low] + [low + e for e in (IMAGE_EXTS if kind == "texture" else MESH_EXTS)]
        aliases = []
        for n in names:
            for old, new in self.state["aliases"].items():
                if posixpath.basename(old) == n and new.lower() in self.files:
                    aliases.append(self.files[new.lower()])
        found = []
        prefix = self.prefix.lower() + "/"
        for n in names:
            for f in self.names.get(n, []):
                if f.lower().startswith(prefix) and f not in found:
                    found.append(f)
        for f in aliases:
            if f.lower().startswith(prefix) and f not in found:
                found.append(f)
        if not found and kind == "mesh" and low.endswith(".dae"):
            for f in self.names.get(low[:-4] + ".cdae", []):
                if f.lower().startswith(prefix):
                    found.append(f)
        return sorted(found)

    def choose_match(self, matches, d, value):
        if len(matches) == 1:
            return matches[0]
        if not matches:
            return None
        same = [m for m in matches if posixpath.dirname(m).lower() == d.lower()]
        if len(same) == 1:
            return same[0]
        if d:
            sub = [m for m in matches if m.lower().startswith(d.lower() + "/")]
            if len(sub) == 1:
                return sub[0]
        parts = value.replace("\\", "/").lower().strip("/").split("/")

        def score(m):
            mp = m.lower().split("/")
            n = 0
            while n < min(len(mp), len(parts)) and mp[-1 - n] == parts[-1 - n]:
                n += 1
            return n

        best = max(score(m) for m in matches)
        top = [m for m in matches if score(m) == best]
        if len(top) == 1 and best >= 2:
            return top[0]
        hashes = {sha256(self.root / m) for m in top}
        if len(hashes) == 1:
            return top[0]
        return None

    def resolve(self, file, value, kind="texture"):
        """Return (status, resolved local path or None, candidates)."""
        d = posixpath.dirname(file)
        raw = value.strip().replace("\\", "/")
        if not raw:
            return "empty", None, []
        if raw.startswith("#"):
            return "special", None, []
        mk = self.key(raw)
        if mk in self.mapping:
            target = self.mapping[mk]
            found = self.find(target, kind)
            if found:
                return "fixed", found, []
            return "missing", None, []

        norm = raw
        if norm.startswith("/"):
            candidates = [norm.lstrip("/")]
        elif norm.startswith(("./", "../")):
            candidates = [posixpath.join(d, norm)]
        elif "/" not in norm:
            candidates = [posixpath.join(d, norm)]
        else:
            first = norm.split("/")[0].lower()
            candidates = [norm] if first in ROOTS else [norm, posixpath.join(d, norm)]

        clean = posixpath.normpath(norm.lstrip("/"))
        parts = clean.split("/")
        foreign = len(parts) > 2 and parts[0].lower() == "levels" and parts[1].lower() != self.level.lower()
        stale = foreign and parts[1].lower() in self.legacy

        direct = None
        for c in candidates:
            direct = self.find(c, kind)
            if direct:
                break

        if stale:
            sub = clean.split("/", 2)[2]
            local = self.find(self.prefix + "/" + sub, kind)
            if not local:
                bare = "/" not in sub
                matches = self.basename_matches(sub, kind)
                local = self.choose_match(matches, d, sub)
                if not local and matches and not direct:
                    return "ambiguous", None, matches
            if local:
                return "fixed", local, []
            if direct:
                return "local", direct, []
            if self.game and self.game.has(raw):
                return "external", None, []
            return "stale", None, []

        if direct:
            requested = raw.lstrip("/")
            return ("local" if requested == direct else "fixed"), direct, []

        if foreign or (parts[0].lower() in ROOTS and "/" in clean and not clean.lower().startswith(self.prefix.lower() + "/")):
            if self.game:
                if self.game.has(raw):
                    return "external", None, []
                matches = self.basename_matches(clean, kind)
                local = self.choose_match(matches, d, clean)
                if local:
                    return "fixed", local, []
                if matches:
                    return "ambiguous", None, matches
                return "missing", None, []
            # A missing asset from another level may have been bundled under the same name.
            if foreign:
                sub = clean.split("/", 2)[2]
                local = self.find(self.prefix + "/" + sub, kind)
                if local:
                    return "fixed", local, []
            return "external", None, []

        matches = self.basename_matches(clean, kind)
        local = self.choose_match(matches, d, clean)
        if local:
            return "fixed", local, []
        if matches:
            return "ambiguous", None, matches
        if self.game and self.game.has(raw):
            return "external", None, []
        return "missing", None, []

    def ref_kind(self, prop, value, file):
        if not isinstance(value, str) or not value.strip():
            return None
        p = base_key(prop)
        v = value.strip()
        ext = posixpath.splitext(v.replace("\\", "/"))[1].lower()
        if p in MESH_PROPS:
            return "mesh"
        if p in TEXTURE_PROPS:
            if p in ("texture", "basetex", "detailtex") and ext not in IMAGE_EXTS and "/" not in v and "\\" not in v:
                # Could be a named resource rather than a file.
                if not self.find(posixpath.join(posixpath.dirname(file), v)):
                    return None
            return "texture"
        if ext in IMAGE_EXTS and (p.endswith(("map", "texture", "tex")) or re.search(r"(?:map|texture|tex)\d*$", p)):
            return "texture"
        return None

    def references(self, include_other=True):
        refs = []
        for f in self.level_files():
            low = f.lower()
            if low.endswith(".cs"):
                text = self.read(f)
                blocks = parse_blocks(text)
                bi = 0
                for pos, span, prop, value in assignments_cs(text):
                    while bi < len(blocks) and blocks[bi].end <= pos:
                        bi += 1
                    b = blocks[bi] if bi < len(blocks) and blocks[bi].start <= pos < blocks[bi].end else None
                    kind = self.ref_kind(prop, value, f)
                    if not kind and include_other:
                        kind = self.explicit_other(prop, value)
                    if kind:
                        refs.append(dict(file=f, span=span, prop=prop, value=value, kind=kind,
                                         owner=b.name if b else "", format="cs"))
            elif low.endswith(".json"):
                text = self.read(f)
                material = low.endswith(".materials.json")
                for m in ASSIGN_JSON.finditer(text):
                    try:
                        prop = json.loads(m.group(1))
                        value = json.loads(m.group(2))
                    except ValueError:
                        continue
                    kind = None
                    if material:
                        kind = self.ref_kind(prop, value, f)
                    elif base_key(prop) in MESH_PROPS:
                        kind = "mesh" if value else None
                    if not kind and include_other:
                        kind = self.explicit_other(prop, value)
                    if kind:
                        refs.append(dict(file=f, span=m.span(2), prop=prop, value=value, kind=kind,
                                         owner="", format="json"))
        return refs

    def explicit_other(self, prop, value):
        if not isinstance(value, str) or len(value) > 1024:
            return None
        if base_key(prop) in ("mapto", "name", "internalname"):
            return None
        k = self.key(value)
        parts = k.split("/")
        ext = posixpath.splitext(k)[1]
        kind = "texture" if ext in IMAGE_EXTS else "mesh" if ext in MESH_EXTS else None
        if not kind:
            return None
        if k in self.state["aliases"] or k in self.mapping:
            return kind
        if len(parts) > 2 and parts[0] == "levels" and parts[1] in self.legacy:
            return kind
        # info.json previews are relative to the level directory; leave them alone.
        return None

    def forest_groups(self):
        groups = collections.defaultdict(list)
        for f in self.level_files():
            if f.lower().endswith(".cs"):
                for b in parse_blocks(self.read(f)):
                    if b.cls.lower() == "tsforestitemdata":
                        groups[b.name.lower()].append((f, b))
        return groups

    def forest_valid(self, f, b):
        shape = b.props.get("shapeFile")
        if shape is None:
            shape = next((v for k, v in b.props.items() if k.lower() == "shapefile"), "")
        if not shape:
            return False
        status, path, _ = self.resolve(f, shape, "mesh")
        if path:
            return True
        return status == "external"

    def save_images(self, rel, image, source, role):
        cache_key = source + "|" + role
        if cache_key in self.state["generated"]:
            old = self.state["generated"][cache_key]
            if old.lower() in self.files:
                return self.files[old.lower()]
        stem, ext = posixpath.splitext(rel)
        suffix = {"color": ".color.png", "opacity": "_o.data.png", "ao": "_ao.data.png"}[role]
        out = stem + suffix
        i = 1
        while out.lower() in self.files or (self.root / out).exists():
            extra = ext.lstrip(".") if i == 1 else str(i)
            out = stem + "_" + extra + suffix
            i += 1
        (self.root / out).parent.mkdir(parents=True, exist_ok=True)
        image.save(self.root / out, format="PNG", compress_level=4)
        self.state["generated"][cache_key] = out
        self.files[out.lower()] = out
        self.names[posixpath.basename(out).lower()].append(out)
        self.log("generate", file=out, source=source, role=role)
        return out

    def fallback(self):
        choice = getattr(self.args, "fallback", None)
        if not choice:
            return None
        existing = self.state.get("fallback")
        if existing and existing.lower() in self.files:
            return self.files[existing.lower()]
        out = self.prefix + "/art/mapfix/fallback_grid.color.png"
        i = 1
        while out.lower() in self.files:
            out = self.prefix + f"/art/mapfix/fallback_grid_{i}.color.png"
            i += 1
        if choice == "generated":
            y, x = np.indices((512, 512))
            arr = np.empty((512, 512, 3), dtype=np.uint8)
            shade = np.where(((x // 64) + (y // 64)) % 2 == 0, 150, 120).astype(np.uint8)
            shade[(x % 64 < 2) | (y % 64 < 2)] = 90
            arr[:] = shade[:, :, None]
            im = Image.fromarray(arr)
        else:
            with Image.open(choice) as src:
                im = src.convert("RGB")
            size = tuple(nearest_power(n) for n in im.size)
            if size != im.size:
                im = im.resize(size, Image.Resampling.LANCZOS)
        (self.root / out).parent.mkdir(parents=True, exist_ok=True)
        im.save(self.root / out, format="PNG")
        self.state["fallback"] = out
        self.reindex()
        self.log("generate", file=out, role="fallback")
        return out

    def convert_dds(self):
        removed_candidates = []
        for f in self.level_files():
            if not f.lower().endswith(".dds"):
                continue
            info = dds_info(self.root / f)
            if not info or not info["unsupported"]:
                continue
            if f.lower() in self.state["aliases"]:
                continue
            stem = posixpath.splitext(f)[0]
            out = stem + ".png"
            i = 0
            while out.lower() in self.files or (self.root / out).exists():
                i += 1
                out = stem + ("_converted" if i == 1 else f"_converted_{i}") + ".png"
            try:
                with Image.open(self.root / f) as im:
                    rgba = im.convert("RGBA")
                    if rgba.getchannel("A").getextrema() == (255, 255):
                        rgba = rgba.convert("RGB")
                    rgba.save(self.root / out, format="PNG")
            except Exception as e:
                self.warn(f"Could not convert DDS {f}: {e}")
                continue
            self.state["aliases"][f.lower()] = out
            removed_candidates.append(f)
            self.reindex()
            self.log("dds_to_png", file=f, target=out)
            self.save_state()
        return removed_candidates

    def relink(self):
        edits = collections.defaultdict(list)
        for r in self.references():
            f, v, kind = r["file"], r["value"], r["kind"]
            status, found, matches = self.resolve(f, v, kind)
            target = None
            if found and status == "fixed":
                target = found
                # Preserve the compiled mesh's original DAE reference when it is equivalent.
                if kind == "mesh" and v.lower().endswith(".dae") and found.lower().endswith(".cdae"):
                    target = found[:-5] + ".dae"
            elif kind == "texture" and status in ("missing", "stale") and getattr(self.args, "fallback", None):
                if base_key(r["prop"]) in ("diffusemap", "colormap", "basecolormap"):
                    target = self.fallback()
                    self.log("fallback", file=f, prop=r["prop"], old=v, target=target)
            if target is None:
                continue
            leading = v.startswith("/") or v.startswith("\\")
            if r["format"] == "json" and f.lower().endswith(".materials.json"):
                leading = leading or v.startswith("/")
            new = ("/" if leading else "") + target
            if new == v:
                continue
            start, end = r["span"]
            encoded = json.dumps(new, ensure_ascii=False) if r["format"] == "json" else new
            edits[f].append((start, end, encoded))
            self.log("relink", file=f, prop=r["prop"], old=v, target=new)
        for f, es in edits.items():
            self.write(f, apply_edits(self.read(f), es))

    def relink_model_images(self, converted):
        if not converted:
            return
        # Collada stores image paths in <init_from>; update those that refer to converted DDS.
        for f in self.level_files():
            if not f.lower().endswith(".dae"):
                continue
            data = (self.root / f).read_bytes()
            if b".dds" not in data.lower():
                continue
            text, enc = decode(data)
            d = posixpath.dirname(f)
            count = 0

            def repl(m):
                nonlocal count
                old = m.group(2)
                v = old.strip()
                if not v.lower().endswith(".dds"):
                    return m.group(0)
                for c in (posixpath.join(d, v), v.lstrip("/")):
                    k = posixpath.normpath(c.replace("\\", "/")).lower()
                    if k in self.state["aliases"]:
                        target = self.state["aliases"][k]
                        try:
                            rel = posixpath.relpath(target, d or ".")
                        except ValueError:
                            rel = target
                        count += 1
                        new = target if v.startswith(("/", "levels/")) else rel
                        return m.group(1) + new + m.group(3)
                return m.group(0)

            newtext = re.sub(r"(<init_from\s*>)([^<>]+)(</init_from\s*>)", repl, text)
            if count:
                self._text[f] = (text, enc)
                self.write(f, newtext)
                self.log("model_images", file=f, count=count)

    def finish_dds(self, converted):
        # Keep an old DDS if any binary asset still contains its filename.
        for old in converted:
            needles = [
                posixpath.basename(old).encode("utf-8"),
                posixpath.basename(old).encode("utf-16-le"),
            ]
            retained = None
            for f in self.list_all():
                if f == old or f.split("/")[0].lower() == "mod_info":
                    continue
                ext = posixpath.splitext(f)[1].lower()
                if ext in IMAGE_EXTS:
                    continue
                data = (self.root / f).read_bytes()
                if ext in (".cs", ".json", ".dae", ".prefab", ".cfg", ".txt", ".lua", ".dml"):
                    hay = data.lower()
                    hits = any(n.lower() in hay for n in needles)
                else:
                    hits = any(n.lower() in data.lower() for n in needles)
                if hits:
                    retained = f
                    break
            if retained:
                self.warn(f"Retained {old} because {retained} still mentions it.")
            else:
                (self.root / old).unlink()
        self.reindex()

    def list_all(self):
        return sorted(self.files.values())

    def clean_forest(self):
        remove = collections.defaultdict(list)
        for name, entries in self.forest_groups().items():
            if len(entries) == 1:
                f, b = entries[0]
                if getattr(self.args, "remove_broken_forest", False) and not self.forest_valid(f, b):
                    remove[f].append(b)
                    self.log("remove_forest", file=f, name=b.name, reason="missing shape")
                continue
            valid = [(f, b) for f, b in entries if self.forest_valid(f, b)]
            if not valid:
                self.warn(f"Duplicate forest item {entries[0][1].name}: no declaration has a usable shape; left unchanged.")
                continue

            def local(entry):
                f, b = entry
                shape = next((v for k, v in b.props.items() if k.lower() == "shapefile"), "")
                return bool(self.resolve(f, shape, "mesh")[1])

            local_valid = [e for e in valid if local(e)]
            candidates = local_valid or valid

            def normalized(b):
                return re.sub(r"\s+", " ", mask_cs(b.text[b.body_start:b.body_end])).strip()

            keep = candidates[0]
            kept_norm = normalized(keep[1])
            if len({normalized(b) for _, b in candidates}) > 1:
                self.warn(
                    f"Duplicate forest item {keep[1].name}: multiple different usable declarations; "
                    "kept all usable ones. Review manually."
                )
                for f, b in entries:
                    if not any(b is vb for _, vb in valid):
                        remove[f].append(b)
                        self.log("remove_forest", file=f, name=b.name, reason="broken duplicate")
                continue
            for f, b in entries:
                if b is not keep[1]:
                    remove[f].append(b)
                    reason = "identical duplicate" if normalized(b) == kept_norm else "broken duplicate"
                    self.log("remove_forest", file=f, name=b.name, reason=reason)
        for f, blocks in remove.items():
            text = self.read(f)
            spans = sorted({(b.start, b.end) for b in blocks})
            self.write(f, apply_edits(text, [(s, e, "") for s, e in spans]))

    def fix_terrain_depth(self):
        for rel in self.level_files():
            if not rel.lower().endswith(".ter.depth.png"):
                continue
            path = self.root / rel
            try:
                with Image.open(path) as src_im:
                    if src_im.mode == "L":
                        continue
                    old_mode = src_im.mode
                    gray = src_im.convert("L")
                gray.save(path, format="PNG", compress_level=6)
                self.log("fix_terrain_depth", file=rel, old_mode=old_mode, new_mode="L")
            except Exception as e:
                self.warn(f"{rel}: cannot convert terrain depth image to 8-bit grayscale: {e}")

    def fix_textures(self):
        converted = self.convert_dds()
        self.relink()
        all_converted = [k for k in self.state["aliases"]]
        self.relink_model_images(all_converted)
        self.finish_dds(converted)
        self.fix_terrain_depth()
        self.clean_forest()
        self.save_state()

    def image(self, rel):
        if rel not in self.image_cache:
            if len(self.image_cache) >= 4:
                self.image_cache.pop(next(iter(self.image_cache)))
            with Image.open(self.root / rel) as src:
                src.load()
                im = src.convert("RGBA")
            size = tuple(nearest_power(n) for n in im.size)
            if im.size != size:
                im = im.resize(size, Image.Resampling.LANCZOS)
                self.warn(f"Resized {rel} to power-of-two dimensions {size[0]}x{size[1]} for v1.5.")
            self.image_cache[rel] = im
        return self.image_cache[rel]

    def get_stage(self, props, key, stage=0):
        if f"{key}[{stage}]" in props:
            return props[f"{key}[{stage}]"]
        if stage == 0:
            return props.get(key)
        return None

    def diffuse(self, file, props):
        first = None
        for s in range(4):
            for key in ("diffuseMap", "baseColorMap", "colorMap"):
                v = self.get_stage(props, key, s)
                if v:
                    if first is None:
                        first = (s, v, None)
                    status, found, _ = self.resolve(file, v, "texture")
                    if found:
                        return s, v, found
        return first or (0, "", None)

    def classify(self, file, b, overrides):
        props = b.props
        if b.name in overrides:
            return overrides[b.name], "override"
        forced = set(getattr(self.args, "force", None) or [])
        selected = forced_name = b.name in forced
        if b.name in set(getattr(self.args, "skip", None) or []):
            return "skip", "excluded by user"

        rel = file[len(self.prefix) + 1:]
        stage, dv, found = self.diffuse(file, props)
        tags = " ".join(str(v) for k, v in props.items() if k.lower().startswith("materialtag"))
        path_words = words(posixpath.dirname(rel))
        name_words = words(b.name)
        tag_words = words(tags)
        tex_words = words(posixpath.basename(dv))

        alpha = truth(props.get("alphaTest"))
        translucent = truth(props.get("translucent"))
        ground_words = {"groundcover", "grass", "grasses", "fern", "ferns", "flower", "flowers", "weed", "weeds", "clover", "reeds"}
        tree_words = {"tree", "trees", "foliage", "leaf", "leaves", "bush", "bushes", "shrub", "shrubs",
                      "vegetation", "undergrowth", "plant", "plants", "palm", "palms", "vine", "vines", "branches"}
        ground_path = bool(path_words & {"groundcover", "grass", "grasses"})
        foliage_path = ground_path or bool(path_words & tree_words)
        nonleaf = bool(name_words & {"trunk", "bark", "stem", "wood", "splinter", "splinters", "root", "roots"})
        foliage = foliage_path or bool((name_words | tag_words) & (tree_words | ground_words))
        # Texture names alone are weaker evidence, but help with generic material names.
        foliage = foliage or bool(tex_words & {"leaves", "leaf", "foliage", "grass"})

        blend = str(props.get("translucentBlendOp", "")).strip()
        additive = blend.lower() in {"add", "additive", "mul", "multiply", "addalpha", "subs", "sub", "premulalphaadd"}
        effect = bool(path_words & {"lights", "light", "skies", "sky", "water", "particles", "effects", "fx"})
        effect = effect or "fx" in {t.lower() for t in tags.split()}
        animated = any(number(props.get(k), 0) != 0 for k in ("scrollSpeed[0]", "rotSpeed[0]")) 
        animated = animated or (props.get("animFlags[0]", "0").lower() not in ("", "0", "0x0", "0x00000000", "false"))
        inherited = ":" in b.args

        if not selected:
            if inherited:
                return "skip", "inherited material"
            if alpha is False and translucent and additive:
                return "skip", "special blending"
            if effect:
                return "skip", "effect, light, sky, or water material"

        all_mode = getattr(self.args, "mode", "auto") == "all"
        if not selected and animated:
            return "skip", "animated material"
        if not selected and not dv:
            return "skip", "material without a diffuse texture"
        layered = sum(1 for i in range(4) if any(self.get_stage(props, k, i) for k in ("diffuseMap", "baseColorMap", "colorMap")))
        if not selected and layered > 1:
            return "skip", "multiple diffuse layers; use --force to convert only the first layer"

        if alpha:
            if foliage and not nonleaf:
                if ground_path or (name_words & ground_words and not path_words & {"tree", "trees"}):
                    return "foliage_ground", ""
                # Grass tagged only through its texture.
                if tex_words & ground_words and not path_words & {"tree", "trees"} and not name_words & tree_words:
                    return "foliage_ground", ""
                return "foliage_tree", ""
            return "cutout", ""
        if translucent:
            road = bool(path_words & {"road", "roads"})
            decal = bool((path_words | tag_words | name_words) & {"decal", "decals"})
            if not selected and not all_mode:
                if road and not decal:
                    return "skip", "legacy road material; use --mode all or --force to convert"
                if found:
                    try:
                        alpha_range = self.image(found).getchannel("A").getextrema()
                    except Exception as e:
                        return "skip", f"cannot read diffuse texture: {e}"
                    explicit = self.get_stage(props, "opacityMap", stage)
                    if alpha_range == (255, 255) and not explicit:
                        return "skip", "translucent material with no diffuse transparency"
            return "blend", ""
        if selected or all_mode or (foliage_path and not translucent):
            return "opaque", ""
        return "skip", "opaque legacy material"

    def load_overrides(self):
        path = getattr(self.args, "overrides", None)
        if not path:
            return {}
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("--overrides must be a JSON object mapping material names to categories")
        for k, v in data.items():
            if v not in KINDS:
                raise ValueError(f"Invalid category {v!r} for {k!r}; choose from {', '.join(KINDS)}")
        return data

    def material_definitions(self):
        defs = collections.defaultdict(list)
        errors = []
        for f in self.level_files():
            low = f.lower()
            if low.endswith(".cs"):
                for b in parse_blocks(self.read(f)):
                    if b.cls.lower() == "material":
                        defs[b.name.lower()].append((f, b))
            elif low.endswith(".materials.json"):
                try:
                    data = json.loads(self.read(f).lstrip("\ufeff"))
                    if not isinstance(data, dict):
                        raise ValueError("expected an object")
                    for name in data:
                        defs[name.lower()].append((f, data[name]))
                except ValueError as e:
                    errors.append(f"{f}: {e}")
        return defs, errors

    def tex(self, file, value):
        if not value:
            return None
        status, found, _ = self.resolve(file, value, "texture")
        if found:
            return "/" + found
        if status == "external":
            return value if value.startswith("/") else "/" + value.replace("\\", "/")
        return None

    def build_material(self, file, b, kind):
        props = b.props
        stage_index, dv, diffuse = self.diffuse(file, props)
        if not diffuse:
            raise ValueError(f"diffuse texture is not bundled locally: {dv or '(none)'}")
        # Never flatten a layered material into a different stage.
        first_stage = None
        for s in range(4):
            if any(self.get_stage(props, k, s) for k in ("diffuseMap", "baseColorMap", "colorMap")):
                first_stage = s
                break
        if first_stage is not None and first_stage != stage_index:
            raise ValueError("first diffuse texture is unresolved; later stages were not substituted")

        im = self.image(diffuse)
        st = {}
        color = self.save_images(diffuse, im.convert("RGB"), diffuse, "color")
        st["baseColorMap"] = "/" + color

        dc = self.get_stage(props, "diffuseColor", stage_index)
        if dc:
            try:
                vals = [float(x) for x in dc.split()]
                if len(vals) == 3:
                    vals.append(1.0)
                if len(vals) == 4:
                    if kind != "blend":
                        vals[3] = 1.0
                    if any(abs(x - 1) > 0.01 for x in vals):
                        st["baseColorFactor"] = vals
            except ValueError:
                self.warn(f"{b.name}: ignored invalid diffuseColor {dc!r}")

        for legacy, modern in (
            ("normalMap", "normalMap"),
            ("detailNormalMap", "detailNormalMap"),
            ("detailMap", "detailMap"),
            ("ambientOcclusionMap", "ambientOcclusionMap"),
        ):
            v = self.get_stage(props, legacy, stage_index)
            if v:
                t = self.tex(file, v)
                if t:
                    st[modern] = t
                else:
                    self.warn(f"{b.name}: dropped unresolved {legacy}: {v}")
        for key in ("detailScale",):
            v = self.get_stage(props, key, stage_index)
            if v and ("detailMap" in st or "detailNormalMap" in st):
                try:
                    vals = [float(x) for x in v.split()]
                    if len(vals) == 1:
                        vals *= 2
                    if len(vals) == 2:
                        st[key] = vals
                except ValueError:
                    pass
        v = self.get_stage(props, "detailNormalMapStrength", stage_index)
        if v is not None and "detailNormalMap" in st:
            st["detailNormalMapStrength"] = number(v, 1)

        st["roughnessFactor"] = 0.85 if kind in ("foliage_tree", "cutout") else 0.9
        st["metallicFactor"] = 0
        st["useAnisotropic"] = True

        opacity_source = diffuse
        explicit = self.get_stage(props, "opacityMap", stage_index)
        if explicit and kind != "opaque":
            _, found, _ = self.resolve(file, explicit, "texture")
            if found:
                # Explicit legacy opacity maps may store opacity in RGB or alpha.
                opacity_source = found
            else:
                raise ValueError(f"explicit opacity map is not bundled locally: {explicit}")

        alpha_image = None
        if kind != "opaque":
            if opacity_source == diffuse:
                alpha_image = self.image(diffuse).getchannel("A")
            else:
                oi = self.image(opacity_source)
                # Use red channel of a separate opacity map, unless alpha carries variation.
                alpha_image = oi.getchannel("R")
                if alpha_image.size != im.size:
                    alpha_image = alpha_image.resize(im.size, Image.Resampling.LANCZOS)
            role = "opacity"
            if explicit and opacity_source != diffuse:
                out = self.save_images(opacity_source, alpha_image, opacity_source + "|explicit|" + diffuse, role)
            else:
                out = self.save_images(diffuse, alpha_image, diffuse, role)
            st["opacityMap"] = "/" + out

        if kind == "foliage_tree" and "ambientOcclusionMap" not in st and alpha_image is not None:
            a = np.asarray(alpha_image, dtype=np.float32)
            ao = np.clip(np.rint(255.0 - 0.27 * a), 0, 255).astype(np.uint8)
            out = self.save_images(diffuse, Image.fromarray(ao), diffuse, "ao") if opacity_source == diffuse else \
                  self.save_images(diffuse, Image.fromarray(ao), opacity_source + "|ao|" + diffuse, "ao")
            st["ambientOcclusionMap"] = "/" + out

        m = {"name": b.name, "mapTo": props.get("mapTo", b.name), "class": "Material"}
        casts = props.get("castShadows")
        if kind in ("foliage_tree", "foliage_ground", "cutout"):
            ar = number(props.get("alphaRef"), 100)
            m["alphaRef"] = int(ar) if ar > 0 else 100
            m["alphaTest"] = True
            m["translucent"] = False
            foliage = kind != "cutout"
            m["doubleSided"] = True if foliage else truth(props.get("doubleSided"))
            if foliage:
                m["invertBackFaceNormals"] = True
                m["subSurface"] = True
                m["subSurfaceIntensity"] = 0.5
                m["castShadows"] = kind == "foliage_tree"
            elif casts is not None:
                m["castShadows"] = truth(casts)
        elif kind == "blend":
            m["translucent"] = True
            op = props.get("translucentBlendOp", "").strip()
            m["translucentBlendOp"] = "LerpAlpha" if op.lower() in ("", "none", "lerpalpha") else op
            m["translucentZWrite"] = True
            m["alphaTest"] = False
            m["castShadows"] = truth(casts) if casts is not None else False
            if truth(props.get("doubleSided")):
                m["doubleSided"] = True
        elif kind == "opaque":
            m["translucent"] = False
            if truth(props.get("doubleSided")):
                m["doubleSided"] = True
            if casts is not None:
                m["castShadows"] = truth(casts)

        if truth(self.get_stage(props, "emissive", stage_index)) or truth(props.get("emissive")):
            st["emissive"] = True
            st["emissiveFactor"] = [1, 1, 1]
            st["emissiveMap"] = st["baseColorMap"]

        m["Stages"] = [st, {}, {}, {}]
        for i in range(4):
            k = f"materialTag{i}"
            if k in props:
                m[k] = props[k]
        if "groundType" in props:
            m["groundType"] = props["groundType"]
        m["version"] = 1.5
        return m

    def convert_materials(self):
        overrides = self.load_overrides()
        defs, errors = self.material_definitions()
        if errors:
            raise ValueError("Cannot parse existing material JSON:\n" + "\n".join(errors))
        known = {name for name in defs}
        requested = list(overrides) + list(getattr(self.args, "force", None) or []) + list(getattr(self.args, "skip", None) or [])
        for name in requested:
            if name.lower() not in known:
                self.warn(f"Requested material not found: {name}")

        for f in list(self.level_files()):
            if not f.lower().endswith(".cs"):
                continue
            text = self.read(f)
            blocks = [b for b in parse_blocks(text) if b.cls.lower() == "material"]
            if not blocks:
                continue
            d = posixpath.dirname(f)
            jpath = posixpath.join(d, "main.materials.json")
            jpath = self.files.get(jpath.lower(), jpath)
            out = {}
            if jpath.lower() in self.files:
                out = json.loads(self.read(jpath).lstrip("\ufeff"))
            edits = []
            for b in blocks:
                kind, reason = self.classify(f, b, overrides)
                if kind == "skip":
                    continue
                if len(defs[b.name.lower()]) > 1:
                    self.warn(f"Skipped duplicate material definition {b.name} in {f}.")
                    continue
                try:
                    m = self.build_material(f, b, kind)
                except Exception as e:
                    self.warn(f"Skipped {b.name} in {f}: {e}")
                    continue
                if any(k.startswith("diffuseMap[") and k != "diffuseMap[0]" and v for k, v in b.props.items()):
                    self.warn(f"{b.name}: additional legacy diffuse stages exist; only the first diffuse stage was converted.")
                out[b.name] = m
                edits.append((b.start, b.end, ""))
                self.log("convert", file=f, material=b.name, category=kind, target=jpath)
            if edits:
                self._text.pop(jpath, None)
                self.write(jpath, json.dumps(out, indent=2, ensure_ascii=False) + "\n")
                rest = apply_edits(text, edits)
                remaining = mask_cs(rest, True).lstrip("\ufeff").strip()
                if remaining:
                    rest = re.sub(r"(?:\r?\n){3,}", "\n\n", rest)
                    self.write(f, rest)
                else:
                    (self.root / f).unlink()
            self.save_state()
            self.reindex()
        self.save_state()

    def repair_existing_json(self):
        """Repair v1.5 materials left behind by an earlier, incomplete conversion."""
        for f in list(self.level_files()):
            if not f.lower().endswith(".materials.json"):
                continue
            try:
                data = json.loads(self.read(f).lstrip("\ufeff"))
            except ValueError as e:
                raise ValueError(f"{f}: {e}")
            if not isinstance(data, dict):
                continue
            changed = False
            for name, m in data.items():
                if not isinstance(m, dict) or m.get("class", "Material") != "Material":
                    continue
                if name in set(getattr(self.args, "skip", None) or []):
                    continue
                if number(m.get("version"), 0) != 1.5:
                    continue
                for st in m.get("Stages", []) or []:
                    if not isinstance(st, dict):
                        continue
                    v = st.get("baseColorMap")
                    if not isinstance(v, str) or not v:
                        continue
                    _, found, _ = self.resolve(f, v, "texture")
                    if not found:
                        continue
                    transparent = truth(m.get("alphaTest")) or truth(m.get("translucent"))
                    needs_color = False
                    low = found.lower()
                    if low.endswith(".dds"):
                        info = dds_info(self.root / found)
                        needs_color = bool(info and not is_srgb_dds(self.root / found))
                    elif low.endswith(IMAGE_EXTS) and not low.endswith(".color.png"):
                        needs_color = True
                    needs_alpha = transparent and not st.get("opacityMap")
                    if not (needs_color or needs_alpha):
                        continue
                    try:
                        im = self.image(found)
                    except Exception as e:
                        self.warn(f"{name}: cannot read {found}: {e}")
                        continue
                    if needs_color:
                        st["baseColorMap"] = "/" + self.save_images(found, im.convert("RGB"), found, "color")
                        changed = True
                    if needs_alpha:
                        alpha = im.getchannel("A")
                        if alpha.getextrema()[0] < 255 or truth(m.get("alphaTest")):
                            st["opacityMap"] = "/" + self.save_images(found, alpha, found, "opacity")
                            changed = True
                    if changed:
                        self.log("repair_json", file=f, material=name)
            if changed:
                self._text.pop(f, None)
                self.write(f, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        self.save_state()


def is_srgb_dds(path):
    with open(path, "rb") as f:
        h = f.read(148)
    if len(h) >= 132 and h[:4] == b"DDS " and h[84:88] == b"DX10":
        dxgi = struct.unpack_from("<I", h, 128)[0]
        return dxgi in (29, 72, 75, 78, 91, 93, 99)
    return False


def analyze(mp):
    counts = collections.Counter()
    issues = []
    refs = mp.references()
    for r in refs:
        status, found, matches = mp.resolve(r["file"], r["value"], r["kind"])
        counts[status] += 1
        if status != "local":
            item = {k: r[k] for k in ("file", "owner", "prop", "value", "kind")}
            item["status"] = status
            if found:
                item["suggested"] = found
            if matches:
                item["candidates"] = matches
            issues.append(item)

    unsupported = []
    generated = set(mp.state.get("generated", {}).values())
    bad_generated = []
    for f in mp.level_files():
        if f.lower().endswith(".dds"):
            info = dds_info(mp.root / f)
            if info is None:
                issues.append(dict(file=f, status="invalid_dds", value=f))
            elif info["unsupported"] and f.lower() not in mp.state["aliases"]:
                unsupported.append(f)
        if f in generated:
            with Image.open(mp.root / f) as im:
                expected = "RGB" if f.endswith(".color.png") else "L"
                if im.mode != expected or not all(is_power(n) for n in im.size):
                    bad_generated.append(f)

    defs, errors = mp.material_definitions()
    duplicates = []
    for name, entries in defs.items():
        if len(entries) > 1:
            duplicates.append({"name": name, "files": [e[0] for e in entries]})

    forest = []
    for name, entries in mp.forest_groups().items():
        if len(entries) > 1 or not mp.forest_valid(*entries[0]):
            forest.append({
                "name": entries[0][1].name,
                "declarations": [
                    {"file": f, "shapeFile": next((v for k, v in b.props.items() if k.lower() == "shapefile"), ""),
                     "usable": mp.forest_valid(f, b)}
                    for f, b in entries
                ],
            })

    overrides = mp.load_overrides()
    planned = []
    skipped = collections.Counter()
    json_repair = []
    for name, entries in defs.items():
        for f, b in entries:
            if isinstance(b, Block):
                kind, reason = mp.classify(f, b, overrides)
                if kind == "skip":
                    skipped[reason] += 1
                else:
                    planned.append({"file": f, "material": b.name, "category": kind})
            elif isinstance(b, dict) and number(b.get("version"), 0) == 1.5:
                for st in b.get("Stages", []) or []:
                    if isinstance(st, dict) and isinstance(st.get("baseColorMap"), str):
                        _, found, _ = mp.resolve(f, st["baseColorMap"], "texture")
                        if found and found.lower().endswith(".dds") and not is_srgb_dds(mp.root / found):
                            json_repair.append({"file": f, "material": b.get("name", name), "issue": "legacy DDS base color"})
                        if found and truth(b.get("alphaTest")) and not st.get("opacityMap"):
                            json_repair.append({"file": f, "material": b.get("name", name), "issue": "alpha-tested material without opacityMap"})

    for f in mp.level_files():
        if f.lower().endswith(".json"):
            try:
                fuse_json(mp.read(f))
            except ValueError as e:
                msg = f"{f}: {e}"
                if msg not in errors:
                    errors.append(msg)

    return {
        "level": mp.level,
        "files": len(mp.level_files()),
        "reference_counts": dict(counts),
        "issues": issues,
        "unsupported_dds": unsupported,
        "duplicate_materials": duplicates,
        "forest_issues": forest,
        "planned_conversions": planned,
        "skipped_legacy_materials": dict(skipped),
        "existing_json_issues": json_repair,
        "invalid_generated_textures": bad_generated,
        "json_errors": errors,
    }


def print_analysis(report, verbose=False, limit=40):
    print(f"Level: {report['level']} ({report['files']} files)")
    c = report["reference_counts"]
    print("References: " + ", ".join(f"{k}={v}" for k, v in sorted(c.items())))
    visible = [i for i in report["issues"] if verbose or i["status"] not in ("external", "special")]
    if not verbose:
        priority = {"missing": 0, "stale": 0, "ambiguous": 0, "invalid_dds": 0, "fixed": 1}
        visible.sort(key=lambda i: priority.get(i["status"], 0))
    for i in visible[:None if verbose else limit]:
        suffix = ""
        if "suggested" in i:
            suffix = " -> " + i["suggested"]
        elif "candidates" in i:
            suffix = " [candidates: " + ", ".join(i["candidates"]) + "]"
        print(f"  [{i['status']}] {i['file']} {i.get('prop', '')}: {i['value']}{suffix}")
    if not verbose and len(visible) > limit:
        print(f"  ... {len(visible) - limit} more; use --verbose or --report")
    for f in report["unsupported_dds"]:
        print(f"  [unsupported DDS] {f}")
    for d in report["duplicate_materials"]:
        print(f"  [duplicate material] {d['name']}: {', '.join(d['files'])}")
    forest = report["forest_issues"]
    for d in (forest if verbose else forest[:limit]):
        entries = "; ".join(f"{e['shapeFile'] or '(no shape)'} ({'usable' if e['usable'] else 'missing'})" for e in d["declarations"])
        print(f"  [forest] {d['name']}: {entries}")
    if not verbose and len(forest) > limit:
        print(f"  ... {len(forest) - limit} more forest issues; use --verbose or --report")
    cats = collections.Counter(p["category"] for p in report["planned_conversions"])
    print(f"Legacy materials eligible for conversion: {len(report['planned_conversions'])}" +
          (" (" + ", ".join(f"{k}={v}" for k, v in sorted(cats.items())) + ")" if cats else ""))
    if verbose:
        for p in report["planned_conversions"]:
            print(f"  [convert:{p['category']}] {p['material']} ({p['file']})")
        for reason, n in sorted(report["skipped_legacy_materials"].items()):
            print(f"  [kept legacy] {n}: {reason}")
    if report["existing_json_issues"]:
        print(f"Existing v1.5 material issues: {len(report['existing_json_issues'])} (repair with convert --repair-existing)")
    for f in report["invalid_generated_textures"]:
        print(f"  [invalid generated texture] {f}")
    for e in report["json_errors"]:
        print(f"  [JSON warning] {e}")


def pack(mp, output, keep_mod_info=False, keep_title=False, overwrite=False):
    output = Path(output)
    if output.exists() and not overwrite:
        raise ValueError(f"Output already exists: {output}. Use --overwrite to replace it.")
    root = mp.root
    files = mp.list_all()
    if not keep_mod_info:
        files = [f for f in files if f.split("/")[0].lower() != "mod_info"]
    fileset = set(files)
    ordered = [f for f in mp.state.get("order", []) if f in fileset]
    seen = set(ordered)
    ordered += sorted(fileset - seen)

    replacements = {}
    info_path = mp.files.get((mp.prefix + "/info.json").lower())
    if info_path and not keep_title:
        try:
            info = json.loads(mp.read(info_path).lstrip("\ufeff"))
            if not isinstance(info, dict):
                raise ValueError("expected an object")
            title = str(info.get("title") or mp.level)
            if not title.endswith("(v0.41 Fixed)"):
                info["title"] = title + " (v0.41 Fixed)"
            replacements[info_path] = (json.dumps(info, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        except ValueError as e:
            mp.warn(f"Could not update level title in {info_path}: {e}")

    defs, errors = mp.material_definitions()
    if errors:
        raise ValueError("Cannot repack; invalid material JSON:\n" + "\n".join(errors))

    output.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".mapfix-", suffix=".zip", dir=output.parent)
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
            for f in ordered:
                if f in replacements:
                    info = zipfile.ZipInfo.from_file(root / f, arcname=f)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    z.writestr(info, replacements[f])
                else:
                    z.write(root / f, arcname=f)
        with zipfile.ZipFile(tmp) as z:
            bad = z.testzip()
            if bad:
                raise ValueError(f"Archive verification failed at {bad}")
        os.replace(tmp, output)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    print(f"Packed {len(ordered)} files: {output}")
    print(f"SHA-256: {sha256(output)}")


@contextlib.contextmanager
def readonly_map(args):
    src = Path(args.input).expanduser().resolve()
    if src.is_dir():
        yield MapData(src, args)
    elif src.is_file() and zipfile.is_zipfile(src):
        with tempfile.TemporaryDirectory(prefix="beamng-mapfix-") as td:
            root = Path(td)
            extract_zip(src, root)
            yield MapData(root, args)
    else:
        raise ValueError(f"Input is not a folder or ZIP archive: {src}")


def check_output(src, dest):
    src, dest = Path(src).resolve(), Path(dest).resolve()
    if src == dest:
        raise ValueError("Output must differ from input; use --in-place only on an extracted working copy.")
    if src.is_dir() and is_within(dest, src):
        raise ValueError("Output must be outside the input folder.")
    if is_within(src, dest):
        raise ValueError("Input must not be inside the output path.")


@contextlib.contextmanager
def writable_map(args):
    src = Path(args.input).expanduser().resolve()
    if not src.exists():
        raise ValueError(f"Input not found: {src}")
    if args.in_place:
        if not src.is_dir():
            raise ValueError("--in-place requires an extracted working folder.")
        if args.output:
            raise ValueError("Use either --output or --in-place, not both.")
        for dp, dn, fn in os.walk(src):
            for n in dn + fn:
                if (Path(dp) / n).is_symlink():
                    raise ValueError("Symbolic links are not supported in an in-place working folder.")
        yield MapData(src, args)
        return
    if not args.output:
        raise ValueError("Specify --output for a new working folder, or --in-place for an existing working copy.")
    dest = Path(args.output).expanduser().resolve()
    check_output(src, dest)
    if dest.exists():
        raise ValueError(f"Output already exists: {dest}. Choose a new working folder.")
    if dest.suffix.lower() == ".zip":
        raise ValueError("Intermediate --output must be a folder. Use 'all' or 'repack' to create a ZIP.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".mapfix-", dir=dest.parent))
    try:
        if src.is_dir():
            copy_folder(src, tmp)
        elif zipfile.is_zipfile(src):
            extract_zip(src, tmp)
        else:
            raise ValueError(f"Input is not a folder or ZIP archive: {src}")
        yield MapData(tmp, args)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def game_running():
    pattern = re.compile(r"^(beamng(?:\.drive)?(?:[._].*)?|beammp-launcher)(?:\.exe)?$", re.I)
    try:
        if os.name == "nt":
            result = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, check=True)
            import csv
            import io
            names = [row[0] for row in csv.reader(io.StringIO(result.stdout)) if row]
        else:
            result = subprocess.run(["ps", "-A", "-o", "comm="], capture_output=True, text=True, check=True)
            names = [posixpath.basename(x.strip()) for x in result.stdout.splitlines()]
            # Proton may run the Windows executable through Wine.
            args = subprocess.run(["ps", "-A", "-o", "args="], capture_output=True, text=True, check=True)
            for line in args.stdout.splitlines():
                parts = line.split()
                for p in parts[:2]:
                    base = p.replace("\\", "/").rsplit("/", 1)[-1]
                    if base.lower().endswith(".exe"):
                        names.append(base)
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError(f"Could not check whether BeamNG is running: {e}")
    return any(pattern.match(n.strip()) for n in names)


def clear_cache(args):
    level = args.level
    if not level or level in (".", "..") or "/" in level or "\\" in level or ":" in level:
        raise ValueError("--level must be a single level folder name.")
    user = Path(args.user_dir).expanduser().resolve()
    if not user.is_dir():
        raise ValueError(f"User directory not found: {user}")
    base = user / "temp" / "levels"
    target = base / level
    if target.is_symlink() or not is_within(target, user) or target.resolve().parent != base.resolve():
        raise ValueError(f"Refusing to clear unexpected cache path: {target}")
    if not target.exists():
        print(f"No cache found: {target}")
        return
    if not args.yes:
        print(f"Would remove: {target}\nRun again with --yes to remove this cache.")
        return
    if game_running():
        raise ValueError("BeamNG is running. Close it before clearing the cache.")
    shutil.rmtree(target)
    print(f"Removed cache: {target}")


def print_changes(mp, verbose):
    counts = collections.Counter(c["action"] for c in mp.changes)
    print("Changes: " + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"))
    if verbose:
        for c in mp.changes:
            print("  " + json.dumps(c, ensure_ascii=False))
    for w in mp.warnings:
        print("Warning: " + w, file=sys.stderr)


def make_parser():
    p = argparse.ArgumentParser(description="Update older BeamNG.drive maps for v0.41.")
    sub = p.add_subparsers(dest="command", required=True)

    def common(name, help_text):
        s = sub.add_parser(name, help=help_text, description=help_text)
        s.add_argument("input", help="Input mod ZIP or extracted mod root")
        s.add_argument("--level", help="Level folder name; optional when the mod contains one level")
        s.add_argument("--legacy-level", action="append", default=[], metavar="NAME",
                       help="Additional vanilla level whose old asset paths should be relinked; repeatable")
        s.add_argument("--mapping", metavar="JSON", help="JSON object mapping old references to replacement files in the mod")
        s.add_argument("--game-dir", metavar="DIR", help="Optional BeamNG installation to check references to game assets")
        s.add_argument("--report", metavar="JSON", help="Write a detailed report to this JSON file")
        s.add_argument("-v", "--verbose", action="store_true", help="Print all details")
        return s

    def conversion(s):
        s.add_argument("--mode", choices=("auto", "all"), default="auto",
                       help="auto: foliage, cutouts and blended surfaces; all: also ordinary opaque and road materials")
        s.add_argument("--force", action="append", default=[], metavar="MATERIAL",
                       help="Convert a named material even if auto mode would skip it; repeatable")
        s.add_argument("--skip", action="append", default=[], metavar="MATERIAL",
                       help="Leave a named material unchanged; repeatable")
        s.add_argument("--overrides", metavar="JSON",
                       help="JSON object mapping material names to: " + ", ".join(KINDS))
        s.add_argument("--repair-existing", action="store_true",
                       help="Also repair base color and opacity maps of existing v1.5 materials")

    def fallback(s):
        s.add_argument("--fallback", metavar="IMAGE",
                       help="Use 'generated' or your own image for missing diffuse textures only")

    def writing(s):
        s.add_argument("-o", "--output", help="New working folder")
        s.add_argument("--in-place", action="store_true", help="Modify an extracted working folder in place")

    def packing(s):
        s.add_argument("--keep-mod-info", action="store_true", help="Keep repository mod_info/ metadata")
        s.add_argument("--keep-title", action="store_true", help="Do not append '(v0.41 Fixed)' to the level title")
        s.add_argument("--overwrite", action="store_true", help="Overwrite an existing output ZIP (never the input)")
        s.add_argument("--strict", action="store_true", help="Refuse to pack if missing, stale or ambiguous references remain")

    a = common("analyze", "Report legacy materials, broken references, unsupported textures and duplicates")
    conversion(a)

    t = common("textures", "Relink texture and mesh paths, convert unsupported DDS files and clean forest duplicates")
    writing(t)
    fallback(t)
    t.add_argument("--remove-broken-forest", action="store_true",
                   help="Also remove non-duplicate forest declarations whose shapes are missing")

    c = common("convert", "Convert legacy materials.cs to Materials v1.5 main.materials.json")
    writing(c)
    conversion(c)

    r = common("repack", "Verify and pack a mod into a separate ZIP with a distinct title")
    r.add_argument("-o", "--output", required=True, help="Output ZIP")
    packing(r)

    al = common("all", "Run texture fixes, material conversion and repacking in one step")
    al.add_argument("-o", "--output", required=True, help="Output ZIP")
    conversion(al)
    fallback(al)
    packing(al)
    al.add_argument("--remove-broken-forest", action="store_true",
                    help="Also remove non-duplicate forest declarations whose shapes are missing")

    cc = sub.add_parser("clear-cache", help="Clear temp/levels/<level> in the BeamNG user folder")
    cc.add_argument("--user-dir", required=True, help="BeamNG.drive/current user folder")
    cc.add_argument("--level", required=True, help="Level folder name")
    cc.add_argument("--yes", action="store_true", help="Actually delete the cache; otherwise only show the path")
    return p


def run_convert(mp, args):
    mp.convert_materials()
    if args.repair_existing:
        mp.repair_existing_json()


def finish_pack(mp, args):
    src = Path(args.input).expanduser().resolve()
    dest = Path(args.output).expanduser().resolve()
    check_output(src, dest)
    if dest.suffix.lower() != ".zip":
        raise ValueError("Packed output must have a .zip extension.")
    report = analyze(mp)
    if args.strict:
        bad = [i for i in report["issues"] if i["status"] in ("missing", "stale", "ambiguous", "invalid_dds")]
        if bad or report["json_errors"] or report["invalid_generated_textures"]:
            raise ValueError("Strict verification failed; run analyze for details.")
    pack(mp, dest, args.keep_mod_info, args.keep_title, args.overwrite)
    return report


def main(argv=None):
    parser = make_parser()
    args = parser.parse_args(argv)
    try:
        report = None
        mp = None
        if args.command == "clear-cache":
            clear_cache(args)
            return 0

        if args.report:
            rp = Path(args.report).expanduser().resolve()
            src = Path(args.input).expanduser().resolve()
            if rp == src or (src.is_dir() and is_within(rp, src)):
                raise ValueError("Write the report outside the input map.")
            if getattr(args, "output", None):
                out = Path(args.output).expanduser().resolve()
                if rp == out or is_within(rp, out):
                    raise ValueError("Write the report outside the output map.")

        if args.command == "analyze":
            with readonly_map(args) as mp:
                report = analyze(mp)
                print_analysis(report, args.verbose)
        elif args.command in ("textures", "convert"):
            with writable_map(args) as mp:
                if args.command == "textures":
                    mp.fix_textures()
                else:
                    run_convert(mp, args)
                print_changes(mp, args.verbose)
                if args.report:
                    report = {"analysis": analyze(mp), "changes": mp.changes, "warnings": mp.warnings}
        elif args.command == "repack":
            with readonly_map(args) as mp:
                report = finish_pack(mp, args)
                for w in mp.warnings:
                    print("Warning: " + w, file=sys.stderr)
        elif args.command == "all":
            src = Path(args.input).expanduser().resolve()
            check_output(src, Path(args.output).expanduser().resolve())
            with tempfile.TemporaryDirectory(prefix="beamng-mapfix-") as td:
                root = Path(td) / "work"
                workargs = argparse.Namespace(**vars(args))
                workargs.output = str(root)
                workargs.in_place = False
                with writable_map(workargs) as mp:
                    mp.fix_textures()
                    run_convert(mp, args)
                # The working directory was moved to its final location on exit.
                previous = mp
                mp = MapData(root, args)
                mp.changes, mp.warnings = previous.changes, previous.warnings
                report = finish_pack(mp, args)
                print_changes(mp, args.verbose)
                print_analysis(report, args.verbose, limit=15)
                report = {"analysis": report, "changes": mp.changes, "warnings": mp.warnings}

        if args.report and report is not None:
            rp = Path(args.report).expanduser()
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"Report: {rp}")
        return 0
    except (ValueError, OSError, zipfile.BadZipFile) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
