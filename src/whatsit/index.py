"""Scan, collapse duplicates, read, label, write."""
import hashlib, os, re, sqlite3, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from . import ocr, scenes
from .store import connect, note_hash, record_use

# Everything gets an entry so it can be found; READABLE is what we can also read.
READABLE = {".png", ".jpg", ".jpeg", ".heic", ".webp", ".gif", ".tiff", ".bmp", ".pdf"}
IMAGE = READABLE | {".mp4", ".mov", ".m4v", ".svg", ".zip", ".sql", ".html", ".csv",
                    ".xlsx", ".docx", ".txt", ".md", ".key", ".pptx", ".ai", ".psd",
                    ".fig", ".sketch", ".json", ".mp3", ".wav", ".aif", ".ttf", ".otf"}
SKIP = ("node_modules", "/.git/", "/Library/", "/.Trash", "/.cache",
        "DerivedData", "/.venv", "__pycache__", "/.whatsit")
HOME = str(Path.home())

def walk(roots):
    seen = set()
    for root in roots:
        root = Path(root).expanduser()
        if root.is_file():
            if root.suffix.lower() in IMAGE:
                yield str(root)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            if any(s in dirpath + "/" for s in SKIP):
                dirnames[:] = []
                continue
            for name in filenames:
                if Path(name).suffix.lower() in IMAGE:
                    p = os.path.join(dirpath, name)
                    if p not in seen:
                        seen.add(p)
                        yield p

def _digest(path):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            head = fh.read(262144)
        return hashlib.blake2b(head + str(size).encode(), digest_size=16).hexdigest(), size
    except OSError:
        return None, 0

GENERIC = {"desktop", "downloads", "documents", "pictures", "movies", "music",
           "archivo", "archive", "files", "sueltos", "brain"}


def _project(path):
    """The first folder under home that actually names something.

    Container folders say nothing about what a file is for, so they are skipped
    and the next level down answers instead.
    """
    try:
        parts = Path(path).relative_to(HOME).parts[:-1]
    except ValueError:
        parts = Path(path).parts[1:-1]
    for part in parts:
        low = part.lower()
        if low in GENERIC or low.startswith("."):
            continue
        return re.sub(r"[^a-z0-9]+", "-", low).strip("-")[:40]
    return ""

class WouldShrink(Exception):
    """A rebuild from these roots would drop things that are still on disk."""

    def __init__(self, lost, total):
        self.lost, self.total = lost, total
        shown = "\n".join(f"    {p.replace(HOME, '~')}" for p in lost[:5])
        more = f"\n    …and {len(lost) - 5:,} more" if len(lost) > 5 else ""
        super().__init__(
            f"Not indexed: this would drop {len(lost):,} of the {total:,} things in "
            f"the catalog, files still on disk outside the folders given:\n{shown}{more}")


def _rows(things, read, labelled):
    rows, fts, pathrows = [], [], []
    for digest, thing in things.items():
        path = thing["paths"][0]
        got = read.get(path, {})
        words, scene = got.get("t", ""), labelled.get(path, "")
        pathwords = re.sub(r"[/_\-.0-9]+", " ", path.replace(HOME, ""))
        rows.append((digest, path, _project(path), words, scene, got.get("w", 0),
                     got.get("h", 0), thing["bytes"], os.path.getmtime(path)
                     if os.path.exists(path) else 0, len(thing["paths"])))
        fts.append((digest, words, scene, pathwords))
        pathrows += [(digest, p) for p in thing["paths"]]
    return rows, fts, pathrows


def _insert(db, rows, fts, pathrows):
    db.executemany("INSERT INTO things VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    db.executemany("INSERT INTO paths VALUES(?,?)", pathrows)
    db.executemany("INSERT INTO fts VALUES(?,?,?,?)", fts)


def would_drop(db, things, scanned):
    """One surviving path for each catalogued thing a rebuild would lose.

    Files deleted from disk since the last index do not count: losing those is
    the point of a rebuild. Neither does a file whose bytes changed, because its
    path is in the new scan.
    """
    scanned = set(scanned)
    stale = {}
    for digest, path in db.execute("SELECT hash, path FROM paths"):
        if digest not in things:
            stale.setdefault(digest, []).append(path)
    lost = []
    for paths in stale.values():
        alive = [p for p in paths if p not in scanned and os.path.exists(p)]
        if alive:
            lost.append(alive[0])
    return sorted(lost)


def add_file(path, db, langs="es-ES,en-US"):
    """Catalog one file beside everything already there. Returns (hash, added)."""
    digest, size = _digest(path)
    if not digest:
        return None, False
    if db.execute("SELECT 1 FROM things WHERE hash=?", (digest,)).fetchone():
        known = db.execute("SELECT 1 FROM paths WHERE hash=? AND path=?",
                           (digest, path)).fetchone()
        if not known:
            db.execute("INSERT INTO paths VALUES(?,?)", (digest, path))
            db.execute("UPDATE things SET copies = copies + 1 WHERE hash=?", (digest,))
            db.commit()
        return digest, not known
    read = {}
    if Path(path).suffix.lower() in READABLE:
        try:
            read = ocr.run([path], langs=langs, workers=1)
        except PermissionError:
            pass
    labelled = scenes.for_paths([path], scenes.vocabulary())
    _insert(db, *_rows({digest: {"paths": [path], "bytes": size}}, read, labelled))
    db.commit()
    return digest, True


def log_use(target, note, db=None):
    """Record a use-note, cataloguing the file first if it is not there yet.

    Returns (hash, added) or (None, False) when the file can be neither found on
    disk nor matched in the catalog. Nothing else in the catalog is touched.
    """
    db = db or connect()
    full = os.path.abspath(os.path.expanduser(target))
    if os.path.isfile(full):
        digest, added = add_file(full, db)
        if digest:
            note_hash(db, digest, note)
            return digest, added
    return record_use(db, target, note), False


def build(roots, langs="es-ES,en-US", say=print, replace=False):
    say("scanning…")
    files = list(walk(roots))
    say(f"  {len(files):,} files")
    if not files:
        return 0, 0

    say("collapsing duplicates…")
    things = {}
    with ThreadPoolExecutor(16) as pool:
        for path, (digest, size) in zip(files, pool.map(_digest, files)):
            if not digest:
                continue
            thing = things.setdefault(digest, {"paths": [], "bytes": size})
            thing["paths"].append(path)
    reps = [t["paths"][0] for t in things.values()]
    say(f"  {len(things):,} things, {len(files) - len(things):,} duplicate copies folded in")

    db = connect()
    if not replace:
        lost = would_drop(db, things, files)
        if lost:
            raise WouldShrink(
                lost, db.execute("SELECT COUNT(*) FROM things").fetchone()[0])

    if not ocr.available():
        say("\n  The text reader is missing, so nothing will be read.")
        say("  This happens when whatsit is installed straight from the git repo,")
        say("  which does not carry the compiled helper. Either install the")
        say("  published package, or build the helper once:")
        say("      git clone https://github.com/RSCAV/whatsit && cd whatsit && ./build_helper.sh\n")
        raise SystemExit(3)

    say("reading what is printed on them…")
    readable = [p for p in reps if Path(p).suffix.lower() in READABLE]
    try:
        read = ocr.run(readable, langs=langs)
    except PermissionError:
        say("\n  macOS blocked reading those files.")
        say("  Give your terminal Full Disk Access in System Settings →")
        say("  Privacy & Security → Full Disk Access, then run this again.\n")
        raise SystemExit(2)
    with_text = sum(1 for v in read.values() if (v.get("t") or "").strip())
    say(f"  {with_text:,} had readable text")

    say("harvesting Apple's own labels…")
    labelled = scenes.for_paths(reps, scenes.vocabulary())
    say(f"  {len(labelled):,} already labelled by macOS")

    keep = db.execute("SELECT hash, note, at FROM used").fetchall()
    db.executescript("DELETE FROM things; DELETE FROM paths; DELETE FROM fts;")
    _insert(db, *_rows(things, read, labelled))
    db.commit()
    return len(things), len(keep)
