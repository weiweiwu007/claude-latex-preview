#!/usr/bin/env python3
"""latex-preview: an Overleaf-style side preview for any LaTeX project.

  serve   compile the document, recompile whenever a source file changes, and
          serve a viewer where the reader can highlight text or draw a box over
          anything (words, equations, plots) and attach a comment.
          Several documents can be served at once (--main a.tex b.tex); the
          viewer then shows one tab per document, each rebuilt live.
          The viewer also has a source editor (Source button): the reader can
          change the LaTeX files directly, and every save rebuilds the PDF.
          Text in the source can be commented on too, like text in the PDF.
  inbox   print the comments waiting for Claude, with the source line each maps to,
          and what the reader changed in the source editor since Claude last looked.
  done    mark a comment done, with an optional reply shown in the viewer.
  status  print the last compile result.

All project state lives in <root>/.latex-preview/ (build files, comments.json,
crops/, events.log, edits/). The .tex files stay the only source of truth.
Standard library only. Needs latexmk and synctex (both ship with TeX Live).
"""
import argparse
import base64
import datetime
import difflib
import glob
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_EXT = {".tex", ".bib", ".sty", ".cls", ".bst", ".bbx", ".cbx", ".tikz", ".pgf",
           ".png", ".jpg", ".jpeg", ".pdf", ".eps", ".svg", ".csv", ".dat"}
SKIP_DIRS = {".latex-preview", ".git", "node_modules", "__pycache__", "build", "out", "_minted"}
# What the viewer's source editor may open and save: LaTeX text files that the watcher also follows.
EDIT_EXT = {".tex", ".bib", ".sty", ".cls", ".bst", ".bbx", ".cbx", ".tikz"}
EDIT_MAX = 2_000_000
QUOTE_MAX = 200_000         # the longest passage a comment on the source keeps
LOOSE_MAX = 20_000          # a longer passage is only looked for letter by letter, not with other line breaks
CTX = 80                    # characters kept on each side of it, to find it again after the file has changed
WORD = re.compile(r"[A-Za-z\u00C0-\u024F]{2,}")


def tex_env():
    extra = ["/Library/TeX/texbin", "/opt/homebrew/bin", "/usr/local/bin"]
    extra += sorted(glob.glob("/usr/local/texlive/*/bin/*"), reverse=True)
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(extra) + os.pathsep + env.get("PATH", "")
    return env


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_VENDOR = None


def vendor_dir():
    """Where a local copy of PDF.js lives: vendor/ beside this file (PDF.js 3.11), else the old copy TeX Live
    ships (figput package), which the viewer uses only when it cannot reach the CDN."""
    global _VENDOR
    if _VENDOR is None:
        cands = [os.path.join(TOOL_DIR, "vendor")]
        cands += sorted(glob.glob("/usr/local/texlive/*/texmf-dist/doc/latex/figput/javascript"), reverse=True)
        cands += sorted(glob.glob("/opt/texlive/*/texmf-dist/doc/latex/figput/javascript"), reverse=True)
        cands += ["/usr/share/texlive/texmf-dist/doc/latex/figput/javascript",
                  "/usr/share/texmf/doc/latex/figput/javascript"]
        _VENDOR = next((d for d in cands if os.path.exists(os.path.join(d, "pdf.js"))
                        and os.path.exists(os.path.join(d, "pdf.worker.min.js"))), "")
    return _VENDOR


def locate(text, quote, before="", after="", near=0):
    """Where a passage that was picked in the source editor is in `text` now: (start, end), or None when it is no
    longer there. Other line breaks or indentation inside the passage still count as the same passage. When it
    occurs more than once, the text that stood around it (`before`, `after`) decides, then the distance from the
    offset `near`; a short passage whose surroundings are gone as well is not taken for one of its other copies.
    A comment on an empty line has no passage: it is the place between `before` and `after`.
    (viewer.html has the same function, for the text in the editor.)"""
    hits = []
    if quote:
        i = text.find(quote)
        while i != -1 and len(hits) < 200:
            hits.append((i, i + len(quote)))
            i = text.find(quote, i + 1)
        words = quote.split()
        if not hits and len(words) > 1 and len(quote) <= LOOSE_MAX:
            for m in re.finditer(r"\s+".join(re.escape(w) for w in words), text):
                hits.append((m.start(), m.end()))
                if len(hits) >= 200:
                    break
    elif before or after:
        # a comment on an empty line: the place where the text before it or after it stands
        places = set()
        for key, shift in ((before[-16:], len(before[-16:])), (after[:16], 0)):
            i, n = (text.find(key) if key else -1), 0
            while i != -1 and n < 200:
                places.add(i + shift)
                i, n = text.find(key, i + 1), n + 1
        hits = [(i, i) for i in sorted(places)]
    need = min(8, len(before) + len(after))
    alone = len(hits) == 1 and len("".join(quote.split())) >= 12
    best = None
    for h in hits:
        n = m = 0
        while n < len(before) and h[0] - 1 - n >= 0 and text[h[0] - 1 - n] == before[-1 - n]:
            n += 1
        while m < len(after) and h[1] + m < len(text) and text[h[1] + m] == after[m]:
            m += 1
        if n + m < need and not alone:
            continue
        key = (n + m, -abs(h[0] - near))
        if best is None or key > best[0]:
            best = (key, h)
    return best[1] if best else None


def guess(text, before, after, near):
    """A place for a passage that cannot be found: where the text that stood before it (or after it) is now, as an
    offset, or None. (The same as guess() in viewer.html.)"""
    for key, shift in ((before[-24:], len(before[-24:])), (after[:24], 0)):
        if len(key) < 12:
            continue
        found, i = [], text.find(key)
        while i != -1 and len(found) < 50:
            found.append(i)
            i = text.find(key, i + 1)
        if found:
            return min(found, key=lambda i: abs(i - near)) + shift
    return None


def line_offset(text, line):
    """Offset of the start of a line (counted from 1); the end of the text for a line past the last."""
    i = 0
    for _ in range(max(0, line - 1)):
        j = text.find("\n", i)
        if j < 0:
            return len(text)
        i = j + 1
    return i


class Doc:
    """One LaTeX document: its main file, its build folder, and its compile state."""

    def __init__(self, ws, main, engine=None):
        self.ws = ws
        self.main = main
        if not os.path.isfile(self.main):
            sys.exit("main file not found: " + self.main)
        self.id = os.path.relpath(self.main, ws.root)      # stable name, used in the API and in comments
        self.title = os.path.basename(self.main)
        self.main_dir = os.path.dirname(self.main)
        self.job = os.path.splitext(os.path.basename(self.main))[0]
        self.build_dir = None                               # set by the workspace
        self.engine = engine or self.detect_engine()
        self.deps = []                                      # ids of documents this one reads labels from
        self.state = {"version": 0, "status": "starting", "errors": [], "pages": None,
                      "compiled_at": None, "seconds": None, "main": self.id, "engine": self.engine}

    # ---------- compile ----------
    def detect_engine(self):
        try:
            head = open(self.main, encoding="utf-8", errors="ignore").read(20000)
        except OSError:
            return "pdflatex"
        if re.search(r"\\usepackage(\[[^\]]*\])?\{(fontspec|unicode-math|xeCJK|polyglossia)\}", head):
            return "lualatex" if "luacode" in head or "luatexja" in head else "xelatex"
        return "pdflatex"

    def external_documents(self):
        """Folders and job names this document names in \\externaldocument{...} (xr package)."""
        try:
            text = open(self.main, encoding="utf-8", errors="ignore").read(400000)
        except OSError:
            return []
        text = "\n".join(re.sub(r"(?<!\\)%.*", "", ln) for ln in text.split("\n"))
        out = []
        for name in re.findall(r"\\externaldocument(?:\[[^\]]*\])*\{([^}]+)\}", text):
            name = re.sub(r"\.(tex|aux)$", "", name.strip())
            out.append((os.path.normpath(os.path.join(self.main_dir, os.path.dirname(name))), os.path.basename(name)))
        return out

    @property
    def pdf(self):
        return os.path.join(self.build_dir, self.job + ".pdf")

    def snapshot(self, cache=None):
        if cache is not None and self.main_dir in cache:
            return cache[self.main_dir]
        snap = {}
        for base, dirs, files in os.walk(self.main_dir):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
            if base.count(os.sep) - self.main_dir.count(os.sep) > 4:
                dirs[:] = []
            for f in files:
                if os.path.splitext(f)[1].lower() in SRC_EXT:
                    p = os.path.join(base, f)
                    if p in self.ws.copied_pdfs:
                        continue  # a copied output, not a source
                    try:
                        snap[p] = os.stat(p).st_mtime_ns
                    except OSError:
                        pass
        if cache is not None:
            cache[self.main_dir] = snap
        return snap

    def compile(self):
        with self.ws.compile_lock:       # one LaTeX run at a time: documents may share a build folder
            self._compile()

    def _compile(self):
        ws = self.ws
        with ws.lock:
            self.state["status"] = "compiling"
            ws.write_state()
        flag = {"pdflatex": "-pdf", "xelatex": "-xelatex", "lualatex": "-lualatex"}[self.engine]
        outdir = os.path.relpath(self.build_dir, self.main_dir)  # relative: no spaces from parent folders
        cmd = ["latexmk", flag, "-synctex=1", "-interaction=nonstopmode", "-halt-on-error",
               "-file-line-error", "-outdir=" + outdir, os.path.basename(self.main)]
        if os.path.exists(self.pdf) and not os.path.exists(os.path.join(self.build_dir, self.job + ".synctex.gz")):
            cmd.insert(1, "-g")       # a PDF built elsewhere without SyncTeX: rebuild once so comments map to source lines
        t0 = time.time()
        before = os.stat(self.pdf).st_mtime_ns if os.path.exists(self.pdf) else None
        try:
            r = subprocess.run(cmd, cwd=self.main_dir, env=tex_env(), capture_output=True, text=True,
                               errors="replace", timeout=300)
            rc, out = r.returncode, r.stdout + "\n" + r.stderr
        except FileNotFoundError:
            rc, out = 127, "latexmk not found. Install TeX Live or MacTeX."
        except subprocess.TimeoutExpired:
            rc, out = 124, "Compile timed out after 300 seconds."
        errors, pages = [], None
        log = os.path.join(self.build_dir, self.job + ".log")
        logtext = open(log, encoding="utf-8", errors="replace").read() if os.path.exists(log) else ""
        m = re.search(r"Output written on .*?\((\d+) pages?", logtext.replace("\n", ""))
        if m:
            pages = int(m.group(1))
        if rc != 0:
            lines = logtext.split("\n")
            for i, ln in enumerate(lines):
                fm = re.match(r"^(\.?/?[^:\n]+\.\w+):(\d+): (.*)", ln)
                if fm:
                    errors.append({"file": fm.group(1), "line": int(fm.group(2)), "message": fm.group(3).strip()})
                elif ln.startswith("! "):
                    ctx = " ".join(x.strip() for x in lines[i:i + 3])
                    errors.append({"file": None, "line": None, "message": ctx[:300]})
            if not errors:
                tail = [x for x in out.strip().split("\n") if x.strip()][-3:]
                errors.append({"file": None, "line": None, "message": " ".join(tail)[:400]})
        after = os.stat(self.pdf).st_mtime_ns if os.path.exists(self.pdf) else None
        with ws.lock:
            if rc == 0 and after is not None:
                if after != before or self.state["version"] == 0:
                    self.state["version"] += 1
                self.state.update(status="ok", errors=[], pages=pages, compiled_at=now(),
                                  seconds=round(time.time() - t0, 1))
                if ws.copy_pdf:
                    try:
                        shutil.copy(self.pdf, os.path.join(self.main_dir, self.job + ".pdf"))
                    except OSError:
                        pass
            else:
                if after is not None and self.state["version"] == 0:
                    self.state["version"] = 1  # show the last good PDF if there is one
                self.state.update(status="error", errors=errors[:8], compiled_at=now(),
                                  seconds=round(time.time() - t0, 1))
            ws.write_state()

    def synctex(self, page, x_pt, y_pt):
        """Map a point on a PDF page (points from the top-left corner) to a source file and line."""
        try:
            r = subprocess.run(["synctex", "edit", "-o", "%d:%.2f:%.2f:%s" % (page, x_pt, y_pt, self.job + ".pdf")],
                               cwd=self.build_dir, env=tex_env(), capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return None
        fm, lm = re.search(r"^Input:(.*)$", r.stdout, flags=re.M), re.search(r"^Line:(\d+)$", r.stdout, flags=re.M)
        if not (fm and lm):
            return None
        path = os.path.normpath(os.path.join(self.build_dir, fm.group(1).strip()))
        if not os.path.exists(path):
            path = os.path.normpath(os.path.join(self.main_dir, fm.group(1).strip()))
        line = int(lm.group(1))
        src = None
        try:
            src = open(path, encoding="utf-8", errors="replace").read().split("\n")[line - 1].strip()[:240]
        except (OSError, IndexError):
            pass
        return {"file": os.path.relpath(path, self.ws.root), "line": line, "text": src}

    def locate(self, path, line):
        """Map a line of a source file to the boxes it produced in the PDF (points from the top-left corner)."""
        for name in (path, os.path.relpath(path, self.main_dir)):
            try:
                r = subprocess.run(["synctex", "view", "-i", "%d:0:%s" % (line, name), "-o", self.job + ".pdf"],
                                   cwd=self.build_dir, env=tex_env(), capture_output=True, text=True, timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                return []
            boxes, cur = [], None
            for ln in r.stdout.split("\n"):
                k, _, v = ln.partition(":")
                if k == "Page":
                    cur = {"page": int(v)}
                    boxes.append(cur)
                elif cur is not None and k in ("h", "v", "W", "H"):
                    try:
                        cur[k] = float(v)
                    except ValueError:
                        pass
            boxes = [{"page": b["page"], "x": b["h"], "y": b["v"] - b["H"], "w": b["W"], "h": b["H"]}
                     for b in boxes if all(k in b for k in ("h", "v", "W", "H"))]
            if boxes:
                return boxes[:40]
        return []


class Workspace:
    """All documents served from one project folder, with one shared list of comments."""

    def __init__(self, root, mains, engine=None, copy_pdf=True):
        self.root = os.path.abspath(root)
        self.state_dir = os.path.join(self.root, ".latex-preview")
        self.crop_dir = os.path.join(self.state_dir, "crops")
        self.comments_file = os.path.join(self.state_dir, "comments.json")
        self.events_file = os.path.join(self.state_dir, "events.log")
        self.inbox_file = os.path.join(self.state_dir, "inbox.md")
        self.state_file = os.path.join(self.state_dir, "state.json")
        self.edit_dir = os.path.join(self.state_dir, "edits")       # what files said before the reader edited them
        self.edits_file = os.path.join(self.edit_dir, "edits.json")
        self.copy_pdf = copy_pdf
        self.lock = threading.RLock()
        self.compile_lock = threading.Lock()
        self.docs, self.copied_pdfs = [], set()
        jobs = {}
        for m in mains:
            m = m if os.path.isabs(m) else os.path.join(self.root, m)
            d = Doc(self, os.path.normpath(m), engine)
            if any(x.id == d.id for x in self.docs):
                continue
            # Documents share one build folder, so one can read another's .aux (xr package).
            # Two files with the same name in different folders get separate build folders.
            if d.job in jobs:
                d.build_dir = os.path.join(self.state_dir, "build-" + re.sub(r"[^A-Za-z0-9]+", "_", d.id))
            else:
                d.build_dir = os.path.join(self.state_dir, "build")
                jobs[d.job] = d
            self.docs.append(d)
            self.copied_pdfs.add(os.path.join(d.main_dir, d.job + ".pdf"))
        if not self.docs:
            sys.exit("no main file given")
        titles = [d.title for d in self.docs]
        for d in self.docs:
            if titles.count(d.title) > 1:
                d.title = d.id
            for folder, job in d.external_documents():
                for x in self.docs:
                    if x is not d and x.job == job and x.main_dir == folder:
                        d.deps.append(x.id)
        for d in self.docs:
            os.makedirs(d.build_dir, exist_ok=True)
        os.makedirs(self.crop_dir, exist_ok=True)
        open(self.events_file, "a").close()
        # Build order: a document that others read labels from is compiled first.
        self.order, left = [], list(self.docs)
        while left:
            ready = [d for d in left if all(i in [o.id for o in self.order] for i in d.deps)] or left[:1]
            self.order.append(ready[0])
            left.remove(ready[0])

    def doc(self, doc_id):
        if not doc_id:
            return self.docs[0]
        return next((d for d in self.docs if d.id == doc_id), None)

    def write_state(self):
        state = dict(self.docs[0].state)          # top level = first document (the layout older versions wrote)
        state["docs"] = [dict(d.state) for d in self.docs]
        tmp = self.state_file + ".tmp"
        json.dump(state, open(tmp, "w"), indent=1)
        os.replace(tmp, self.state_file)

    def read_state(self):
        """Fill in the compile state a running server last wrote (used by status, inbox, done)."""
        try:
            st = json.load(open(self.state_file))
        except (OSError, ValueError):
            return
        rows = st.get("docs") or [st]
        for d in self.docs:
            row = next((r for r in rows if r.get("main") == d.id), None)
            if row is None and len(rows) == 1 and len(self.docs) == 1:
                row = rows[0]
            if row:
                d.state.update({k: v for k, v in row.items() if k != "docs"})

    def watch(self):
        last = {}
        cache = {}
        for d in self.order:
            last[d.id] = d.snapshot(cache)
        for d in self.order:
            d.compile()
        while True:
            time.sleep(0.6)
            cache = {}
            changed = [d.id for d in self.order if d.snapshot(cache) != last[d.id]]
            if not changed:
                continue
            time.sleep(0.25)  # let a multi-file save settle
            cache = {}
            for d in self.order:
                last[d.id] = d.snapshot(cache)
            rebuilt = set()
            for d in self.order:
                if d.id in changed or any(i in rebuilt for i in d.deps):
                    v0 = d.state["version"]
                    d.compile()
                    if d.state["version"] != v0:
                        rebuilt.add(d.id)

    def refine(self, src, passage):
        """SyncTeX can name the wrong place: for text beside a float it tends to answer with the float. When the
        reader picked words in the PDF, look for those words in the source: a match near SyncTeX's line confirms it;
        otherwise a single match elsewhere in the project's .tex files replaces it. Commented-out lines do not count.
        `src` is SyncTeX's answer ({"file", "line", "text"} or None); the same shape is returned."""
        words = WORD.findall(unicodedata.normalize("NFKC", passage or ""))[:5]
        if len(words) < 3:
            return src
        files = [f["path"] for f in self.editable_files() if f["path"].lower().endswith(".tex")]
        if src and src["file"] in files:
            files.remove(src["file"])
            files.insert(0, src["file"])
        texts, plain = {}, {}
        for rel in files:
            try:
                texts[rel] = open(os.path.join(self.root, rel), encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            # comments blanked out, same length: a match can neither start in one nor reach across one's words
            plain[rel] = re.sub(r"(?<!\\)%.*", lambda m: " " * len(m.group(0)), texts[rel])
        for n in range(len(words), 2, -1):
            pat = re.compile(r"\b" + r"[\s\S]{0,40}?".join(re.escape(w) for w in words[:n]), re.I)
            hits = []
            for rel, text in plain.items():
                for m in pat.finditer(text):
                    hits.append((rel, text.count("\n", 0, m.start()) + 1))
                    if len(hits) > 40:
                        break
            if not hits:
                continue
            near = [h for h in hits if src and h[0] == src["file"] and abs(h[1] - src["line"]) <= 60]
            if near:
                rel, line = min(near, key=lambda h: abs(h[1] - src["line"]))
            elif len(hits) == 1:
                rel, line = hits[0]
            else:
                return src          # the words occur in several places: SyncTeX's answer stands
            return {"file": rel, "line": line, "text": texts[rel].split("\n")[line - 1].strip()[:240]}
        return src

    # ---------- the viewer's source editor ----------
    def editable_files(self):
        """The text sources the viewer may open and save: LaTeX files under the folders of the served documents."""
        mains = {d.main for d in self.docs}
        seen = {}
        for d in self.docs:
            for p in d.snapshot():
                if p in seen or os.path.splitext(p)[1].lower() not in EDIT_EXT:
                    continue
                try:
                    seen[p] = {"path": os.path.relpath(p, self.root), "size": os.path.getsize(p), "main": p in mains}
                except OSError:
                    pass
        kind = {".tex": 0, ".tikz": 0, ".bib": 1}
        return sorted(seen.values(), key=lambda f: (not f["main"], kind.get(os.path.splitext(f["path"])[1].lower(), 2),
                                                    f["path"].lower()))

    def edit_path(self, rel):
        """Absolute path of a file the viewer may read and write, or None: a file that editable_files would list
        (the same rules as the watcher's walk, checked directly so that no walk is needed for every request)."""
        if not isinstance(rel, str) or not rel or "\x00" in rel:
            return None
        p = os.path.normpath(os.path.join(self.root, rel))
        if os.path.splitext(p)[1].lower() not in EDIT_EXT or not os.path.isfile(p) or p in self.copied_pdfs:
            return None
        for d in self.docs:
            sub = os.path.relpath(p, d.main_dir).split(os.sep)
            dirs = sub[:-1]
            if sub[0] == os.pardir or len(dirs) > 5 or any(x in SKIP_DIRS or x.startswith(".") for x in dirs):
                continue
            # a linked folder is not walked, so nothing below one can be opened
            if not any(os.path.islink(os.path.join(d.main_dir, *dirs[:i + 1])) for i in range(len(dirs))):
                return p
        return None

    def read_source(self, rel):
        """(file as the editor shows it, None) or (None, why not). Line ends are shown as \\n."""
        p = self.edit_path(rel)
        if p is None:
            return None, "not a file that can be edited here"
        try:
            raw = open(p, "rb").read()
        except OSError as e:
            return None, e.strerror or "cannot read the file"
        if len(raw) > EDIT_MAX:
            return None, "the file is too large to edit here"
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None, "the file is not UTF-8 text"
        return {"path": os.path.relpath(p, self.root), "text": text.replace("\r\n", "\n"),
                "hash": hashlib.sha1(raw).hexdigest(), "crlf": "\r\n" in text}, None

    def write_source(self, rel, text, base):
        """Save the editor's text. `base` is the hash the editor last saw: when the file on disk is no longer that
        version (Claude or another program changed it), nothing is written and the new version is returned."""
        if not isinstance(text, str):
            return 400, {"error": "no text"}
        with self.lock:
            cur, err = self.read_source(rel)
            if cur is None:
                return 400, {"error": err}
            if base != cur["hash"]:
                return 409, {"error": "the file changed on disk", "text": cur["text"], "hash": cur["hash"]}
            new = text.replace("\r\n", "\n")
            if new == cur["text"]:
                return 200, {"hash": cur["hash"], "saved": False}
            raw = (new.replace("\n", "\r\n") if cur["crlf"] else new).encode("utf-8")
            if len(raw) > EDIT_MAX:
                return 400, {"error": "the text is too large to save here"}
            target = os.path.realpath(self.edit_path(rel))      # a linked file is written where it really lives
            tmp = target + ".lp-tmp"
            try:
                with open(tmp, "wb") as f:
                    f.write(raw)
                try:
                    shutil.copymode(target, tmp)
                except OSError:
                    pass
                os.replace(tmp, target)
            except OSError as e:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                return 500, {"error": e.strerror or "cannot write the file"}
            self.note_edit(cur["path"], cur["text"])
            return 200, {"hash": hashlib.sha1(raw).hexdigest(), "saved": True}

    def load_edits(self):
        try:
            return json.load(open(self.edits_file))
        except (OSError, ValueError):
            return {}

    def save_edits(self, idx):
        os.makedirs(self.edit_dir, exist_ok=True)
        tmp = self.edits_file + ".tmp"
        json.dump(idx, open(tmp, "w"), indent=1)
        os.replace(tmp, self.edits_file)

    def note_edit(self, rel, before):
        """Keep what a file said before the reader's first save, so `inbox` can show Claude what the reader changed.
        Once Claude has been shown a file's changes, the reader's next save starts a new comparison."""
        idx = self.load_edits()
        row = idx.get(rel)
        if row is None or row.get("shown"):
            os.makedirs(self.edit_dir, exist_ok=True)
            name = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16] + ".orig"
            with open(os.path.join(self.edit_dir, name), "w", encoding="utf-8", newline="") as f:
                f.write(before)
            row = idx[rel] = {"orig": name, "first": now(), "saves": 0}
        row["last"] = now()
        row["saves"] += 1
        self.save_edits(idx)

    # ---------- comments ----------
    def load(self):
        if not os.path.exists(self.comments_file):
            return {"next": 1, "comments": []}
        try:
            return json.load(open(self.comments_file))
        except (OSError, ValueError):
            return {"next": 1, "comments": []}

    def save(self, data):
        tmp = self.comments_file + ".tmp"
        json.dump(data, open(tmp, "w"), indent=1, ensure_ascii=False)
        os.replace(tmp, self.comments_file)

    def comments_version(self):
        try:
            return os.stat(self.comments_file).st_mtime_ns
        except OSError:
            return 0

    def add_comment(self, body):
        d = self.doc(body.get("doc") or "") or self.docs[0]
        if body.get("kind") == "source":
            return self.add_source_comment(d, body)
        with self.lock:
            data = self.load()
            cid = data["next"]
            data["next"] = cid + 1
            rects = body.get("rects") or []
            page = int(body.get("page", 1))
            source = None
            if rects and body.get("page_w") and body.get("page_h"):
                r0 = rects[0]
                x = (r0["x"] + min(r0["w"], 0.02)) * float(body["page_w"])
                y = (r0["y"] + r0["h"] / 2.0) * float(body["page_h"])
                source = d.synctex(page, x, y)
                if body.get("kind", "text") == "text":      # a boxed figure keeps SyncTeX's answer: its words are labels
                    source = self.refine(source, body.get("text"))
            crop = None
            if body.get("crop", "").startswith("data:image/png;base64,"):
                crop = os.path.join(self.crop_dir, "%d.png" % cid)
                open(crop, "wb").write(base64.b64decode(body["crop"].split(",", 1)[1]))
                crop = os.path.relpath(crop, self.root)
            c = {"id": cid, "status": "open", "kind": body.get("kind", "text"), "doc": d.id, "page": page,
                 "rects": rects, "text": (body.get("text") or "").strip()[:2000],
                 "note": (body.get("note") or "").strip(), "source": source, "crop": crop, "created": now(),
                 "version": d.state["version"], "reply": None}
            data["comments"].append(c)
            self.save(data)
            return c

    def add_source_comment(self, d, body):
        """A comment on a passage of a source file, made in the viewer's source editor. None for a file that the
        editor could not open."""
        p = self.edit_path(body.get("file"))
        if p is None:
            return None
        with self.lock:
            data = self.load()
            cid = data["next"]
            data["next"] = cid + 1
            c = {"id": cid, "status": "open", "kind": "source", "doc": d.id, "page": 0, "rects": [], "text": "",
                 "note": (body.get("note") or "").strip(), "source": {"file": os.path.relpath(p, self.root)},
                 "anchor": {}, "crop": None, "created": now(), "version": d.state["version"], "reply": None}
            self.place(c, body)
            data["comments"].append(c)
            self.save(data)
            return c

    @staticmethod
    def place(c, a):
        """Record where the passage of a comment on the source is. The viewer follows the passage while the file is
        edited and reports here; `inbox` looks it up again in the file, so these values only have to be close."""
        def text(key, limit, tail=False):
            v = a.get(key)
            v = v if isinstance(v, str) else ""
            return v[-limit:] if tail else v[:limit]

        def number(key, default):
            try:
                return max(1, int(a.get(key)))
            except (TypeError, ValueError):
                return default
        src = c["source"]
        if isinstance(a.get("text"), str):
            c["text"] = a["text"][:QUOTE_MAX]
        src["line"] = number("line", src.get("line") or 1)
        src["end_line"] = max(src["line"], number("end_line", src["line"]))
        src["text"] = text("line_text", 240).strip()
        c["anchor"] = {"before": text("before", CTX, True), "after": text("after", CTX), "lost": a.get("lost") is True}

    def update_comment(self, cid, patch):
        with self.lock:
            data = self.load()
            for c in data["comments"]:
                if c["id"] == cid:
                    for k in ("note", "status", "reply"):
                        if k in patch:
                            c[k] = patch[k]
                    if c.get("kind") == "source" and isinstance(patch.get("anchor"), dict):
                        self.place(c, patch["anchor"])
                    self.save(data)
                    return c
        return None

    def delete_comment(self, cid):
        with self.lock:
            data = self.load()
            keep = [c for c in data["comments"] if c["id"] != cid]
            if len(keep) != len(data["comments"]):
                data["comments"] = keep
                self.save(data)
                crop = os.path.join(self.crop_dir, "%d.png" % cid)
                if os.path.exists(crop):
                    os.remove(crop)
                return True
        return False

    def send(self):
        with self.lock:
            data = self.load()
            ids = []
            for c in data["comments"]:
                if c["status"] == "open":
                    c["status"] = "sent"
                    c["sent_at"] = now()
                    ids.append(c["id"])
            if ids:
                self.save(data)
            self.write_inbox(data)
            if ids:
                with open(self.events_file, "a") as f:
                    f.write("SENT %s %d comment%s: #%s\n" % (now(), len(ids), "" if len(ids) == 1 else "s",
                                                             ", #".join(str(i) for i in ids)))
            return ids

    def write_inbox(self, data=None):
        data = data or self.load()
        open(self.inbox_file, "w", encoding="utf-8").write(format_inbox(self, data))


def format_inbox(ws, data, include_open=False):
    want = ("sent", "open") if include_open else ("sent",)
    rows = [c for c in data["comments"] if c["status"] in want]
    many = len(ws.docs) > 1
    out = ["# Comments waiting for Claude (%d)" % len(rows), ""]
    for d in ws.docs:
        out.append("Document: %s   Compile: %s, %s pages" % (d.id, d.state.get("status"), d.state.get("pages")))
    out.append("")
    for c in rows:
        src = c.get("source") or {}
        if c.get("kind") == "source":
            out += source_entry(ws, c) + [""]
            continue
        where = ("%s  page %d" % (c.get("doc") or ws.docs[0].id, c["page"])) if many else "page %d" % c["page"]
        out.append("## #%d  [%s]  %s  (%s)" % (c["id"], c["status"], where, c["kind"]))
        out.append("Comment: " + (c["note"] or "(no text)"))
        if c.get("text"):
            out.append("Highlighted: " + c["text"].replace("\n", " ")[:600])
        if src:
            out.append("Source: %s:%s   %s" % (src.get("file"), src.get("line"), src.get("text") or ""))
        if c.get("crop"):
            out.append("Image of the highlighted area: " + os.path.join(ws.root, c["crop"]))
        out.append("")
    if not rows:
        out.append("Nothing waiting.")
    return "\n".join(out) + "\n"


def source_entry(ws, c):
    """The inbox lines of a comment made on the source. The passage is looked up in the file as it is now, so the
    line is right even after the file was edited since."""
    src, an = c.get("source") or {}, c.get("anchor") or {}
    rel, line = src.get("file"), src.get("line") or 1
    end, first, state = max(line, src.get("end_line") or line), src.get("text") or "", "unread"
    f = ws.read_source(rel)[0]
    if f is not None:
        text = f["text"]
        before, after, near = an.get("before") or "", an.get("after") or "", line_offset(text, line)
        hit = locate(text, c.get("text") or "", before, after, near)
        lines = text.split("\n")
        if hit:
            line = text.count("\n", 0, hit[0]) + 1
            end = text.count("\n", 0, max(hit[0], hit[1] - 1)) + 1
            state = "found"
        else:
            at = guess(text, before, after, near)
            line = end = min(line, len(lines)) if at is None else text.count("\n", 0, at) + 1
            state = "moved" if c.get("text") else "found"
        first = lines[line - 1].strip()[:240]
    out = ["## #%d  [%s]  %s:%d%s  (source)" % (c["id"], c["status"], rel, line, "-%d" % end if end > line else ""),
           "Comment: " + (c["note"] or "(no text)")]
    quote = " ".join((c.get("text") or "").split())
    if quote:
        out.append("Selected source: " + clip(quote, 600))
    if state == "moved":
        first = "(the selected text is no longer in the file in this form; this is about where it was)"
    elif state == "unread":
        first = "(this file cannot be read now)"
    out.append("Source: %s:%d   %s" % (rel, line, first or "(an empty line)"))
    return out


def clip(s, limit=220):
    return s if len(s) <= limit else s[:limit] + "…"


def clip_pair(a, b, keep=70, limit=260):
    """Two versions of one long line, cut down to the part that differs and a little text around it."""
    if len(a) <= limit and len(b) <= limit:
        return a, b
    n, i, j = min(len(a), len(b)), 0, 0
    while i < n and a[i] == b[i]:
        i += 1
    while j < n - i and a[len(a) - 1 - j] == b[len(b) - 1 - j]:
        j += 1

    def cut(t):
        lo, hi = max(0, i - keep), min(len(t), len(t) - j + keep)
        mid = t[lo:hi]
        if len(mid) > 2 * limit:
            mid = mid[:limit] + " … " + mid[-limit:]
        return ("…" if lo > 0 else "") + mid + ("…" if hi < len(t) else "")
    return cut(a), cut(b)


def format_edits(ws, mark_shown=False, again=False):
    """What changed in the files the reader edited in the viewer's source editor, as short before/after listings.
    A file's listing is printed in full once; after that one line recalls it until the reader edits the file again."""
    idx = ws.load_edits()
    out, before, fresh = [], [], False
    for rel in sorted(idx):
        row = idx[rel]
        try:
            old = open(os.path.join(ws.edit_dir, row["orig"]), encoding="utf-8", newline="").read().split("\n")
            new = open(os.path.join(ws.root, rel), encoding="utf-8", errors="replace", newline="").read()
        except (OSError, KeyError):
            continue
        new = new.replace("\r\n", "\n").split("\n")
        if old == new:
            continue
        if row.get("shown") and not again:
            before.append("%s (last saved %s)" % (rel, row.get("last")))
            continue
        n = row.get("saves", 1)
        out.append("## %s  (%d save%s, last at %s)" % (rel, n, "" if n == 1 else "s", row.get("last")))
        body = []
        for group in difflib.SequenceMatcher(None, old, new, autojunk=False).get_grouped_opcodes(1):
            body.append("@@ line %d @@" % (group[0][3] + 1))
            for tag, i1, i2, j1, j2 in group:
                if tag == "equal":
                    body += ["  " + clip(x) for x in new[j1:j2]]
                elif tag == "replace" and i2 - i1 == j2 - j1:
                    for a, b in zip(old[i1:i2], new[j1:j2]):
                        a, b = clip_pair(a, b)
                        body += ["- " + a, "+ " + b]
                else:
                    body += ["- " + clip(x) for x in old[i1:i2]] + ["+ " + clip(x) for x in new[j1:j2]]
        if len(body) > 80:
            body = body[:80] + ["… %d more lines; the text before the edits is in %s"
                                % (len(body) - 80, os.path.join(ws.edit_dir, row["orig"]))]
        out += body + [""]
        if mark_shown and not row.get("shown"):
            row["shown"] = now()
            fresh = True
    if fresh:
        ws.save_edits(idx)
    recall = "Shown before (`inbox --edits` prints them again): " + "; ".join(before)
    if not out:
        return "# Source edits by the user: nothing new\n\n" + recall + "\n" if before else ""
    head = ["# Files the user edited in the preview's source editor", "",
            "Each listing compares a file as it is now with how it was before the user's first edit there, so it may",
            "also hold changes that you or another program made since. The files on disk already contain all of it.",
            "Keep the user's changes, and read a file again before you edit it.", ""]
    return "\n".join(head + out + ([recall, ""] if before else []))


class Handler(http.server.BaseHTTPRequestHandler):
    ws = None
    edit = True                    # False with --no-edit: the viewer then only shows the PDF and takes comments
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 30_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _where(self):
        u = urllib.parse.urlsplit(self.path)
        return u.path, (urllib.parse.parse_qs(u.query).get("doc") or [""])[0]

    def _arg(self, name):
        return (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get(name) or [""])[0]

    def _editor(self):
        """True for a request from the viewer page that this server served, when editing is on. The source editor
        reads and writes files, so it answers nobody else: the Host has to be this machine (not some other name
        that was pointed at 127.0.0.1), and a request that says where it comes from has to come from this page."""
        if not self.edit:
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        name = host[:host.find("]") + 1] if host.startswith("[") else host.rsplit(":", 1)[0]
        if not (name in ("localhost", "127.0.0.1", "[::1]") or name.endswith(".localhost")):
            return False
        if (self.headers.get("Sec-Fetch-Site") or "same-origin").lower() not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        return origin is None or urllib.parse.urlsplit(origin).netloc.lower() == host

    def do_GET(self):
        ws = self.ws
        path, doc_id = self._where()
        if path in ("/", "/index.html"):
            return self._send(200, open(os.path.join(TOOL_DIR, "viewer.html"), "rb").read(), "text/html; charset=utf-8")
        if path == "/pdf":
            d = ws.doc(doc_id)
            if d is None or not os.path.exists(d.pdf):
                return self._send(404, {"error": "no pdf yet"})
            return self._send(200, open(d.pdf, "rb").read(), "application/pdf")
        if path == "/api/state":
            d = ws.doc(doc_id) or ws.docs[0]      # an unknown name falls back to the first document
            with ws.lock:
                s = dict(d.state)
                s["docs"] = [{"id": x.id, "title": x.title, "status": x.state["status"],
                              "version": x.state["version"], "pages": x.state["pages"]} for x in ws.docs]
            s["comments_version"] = ws.comments_version()
            try:   # a Claude session that is listening touches this file every few seconds
                s["listening"] = time.time() - os.stat(os.path.join(ws.state_dir, "listening")).st_mtime < 20
            except OSError:
                s["listening"] = False
            s["doc"] = d.id
            s["title"] = d.title
            s["root"] = os.path.basename(ws.root)
            s["edit"] = bool(self.edit)
            s["srcnote"] = bool(self.edit)        # comments can be made on the source (older servers: no such key)
            return self._send(200, s)
        if path in ("/api/files", "/api/file", "/api/source", "/api/locate"):
            if not self._editor():
                return self._send(403, {"error": "the source editor does not answer this request"})
            if path == "/api/files":
                return self._send(200, {"files": ws.editable_files()})
            if path == "/api/file":
                f, err = ws.read_source(self._arg("path"))
                if f is None:
                    return self._send(404, {"error": err})
                if self._arg("known") == f["hash"]:
                    return self._send(200, {"same": True, "hash": f["hash"]})
                return self._send(200, f)
            d = ws.doc(doc_id) or ws.docs[0]
            if path == "/api/source":            # a place on a PDF page -> source file and line
                try:
                    src = d.synctex(int(self._arg("page")), float(self._arg("x")), float(self._arg("y")))
                except ValueError:
                    src = None
                src = ws.refine(src, self._arg("words"))
                if not src:
                    return self._send(200, {"error": "no source line for this place"})
                src["editable"] = ws.edit_path(src["file"]) is not None
                return self._send(200, src)
            p = ws.edit_path(self._arg("path"))  # /api/locate: a source line -> boxes on PDF pages
            try:
                line = int(self._arg("line"))
            except ValueError:
                line = 0
            return self._send(200, {"boxes": d.locate(p, line) if p and line > 0 else []})
        if path == "/api/comments":
            return self._send(200, ws.load()["comments"])
        if path in ("/vendor/pdf.js", "/vendor/pdf.worker.min.js"):
            f = os.path.join(vendor_dir(), os.path.basename(path)) if vendor_dir() else ""
            if f and os.path.exists(f):
                return self._send(200, open(f, "rb").read(), "application/javascript")
            return self._send(404, {"error": "no local pdf.js"})
        m = re.match(r"^/crop/(\d+)\.png$", path)
        if m:
            f = os.path.join(ws.crop_dir, m.group(1) + ".png")
            if os.path.exists(f):
                return self._send(200, open(f, "rb").read(), "image/png")
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        ws = self.ws
        path, doc_id = self._where()
        if path == "/api/comments":
            body = self._body()
            body.setdefault("doc", doc_id)
            c = ws.add_comment(body)
            return self._send(200 if c else 400, c or {"error": "this file cannot be commented on here"})
        m = re.match(r"^/api/comments/(\d+)$", path)
        if m:
            c = ws.update_comment(int(m.group(1)), self._body())
            return self._send(200 if c else 404, c or {"error": "no such comment"})
        if path == "/api/send":
            return self._send(200, {"sent": ws.send()})
        if path == "/api/file":
            if not self._editor() or not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                return self._send(403, {"error": "the source editor does not answer this request"})
            body = self._body()
            code, res = ws.write_source(body.get("path"), body.get("text"), body.get("base"))
            return self._send(code, res)
        if path == "/api/recompile":
            d = ws.doc(doc_id) or ws.docs[0]
            threading.Thread(target=d.compile, daemon=True).start()
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})

    def do_DELETE(self):
        m = re.match(r"^/api/comments/(\d+)$", self._where()[0])
        if m and self.ws.delete_comment(int(m.group(1))):
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})


def find_main(root):
    cands = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            if f.endswith(".tex"):
                p = os.path.join(base, f)
                try:
                    if "\\documentclass" in open(p, encoding="utf-8", errors="ignore").read(6000):
                        cands.append(p)
                except OSError:
                    pass
    return cands


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "inbox", "done", "status"):
        s = sub.add_parser(name)
        s.add_argument("--root", default=os.getcwd(), help="project folder (state goes in <root>/.latex-preview)")
        s.add_argument("--main", nargs="+", help="main .tex file(s), absolute or relative to --root; "
                                                 "several files give one tab each in the viewer")
        if name == "serve":
            s.add_argument("--port", type=int, default=8931)
            s.add_argument("--engine", choices=["pdflatex", "xelatex", "lualatex"])
            s.add_argument("--no-copy", action="store_true", help="do not copy the PDF next to the .tex file")
            s.add_argument("--no-edit", action="store_true", help="no source editor in the viewer: the server "
                                                                  "then never writes to the LaTeX files")
        if name == "inbox":
            s.add_argument("--all", action="store_true", help="also list comments not yet sent")
            s.add_argument("--edits", action="store_true", help="print the reader's source edits again, also "
                                                                "those already shown")
        if name == "done":
            s.add_argument("id", type=int)
            s.add_argument("--reply", default=None, help="one line shown to the reader under the comment")
    a = ap.parse_args()
    root = os.path.abspath(a.root)
    mains = a.main
    if not mains:
        state = os.path.join(root, ".latex-preview", "state.json")
        if os.path.exists(state):
            try:
                st = json.load(open(state))
            except (OSError, ValueError):
                st = {}
            mains = [d.get("main") for d in st.get("docs") or [] if d.get("main")] or \
                    ([st["main"]] if st.get("main") else None)
        if not mains:
            cands = find_main(root)
            if len(cands) != 1:
                sys.exit("pass --main; candidates: " + ", ".join(os.path.relpath(c, root) for c in cands))
            mains = cands
    ws = Workspace(root, mains, getattr(a, "engine", None), not getattr(a, "no_copy", False))
    if a.cmd == "serve":
        Handler.ws = ws
        Handler.edit = not a.no_edit
        threading.Thread(target=ws.watch, daemon=True).start()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
        srv.daemon_threads = True
        print("latex-preview: %s  ->  http://localhost:%d" % (", ".join(d.id for d in ws.docs), a.port), flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return
    ws.read_state()
    if a.cmd == "status":
        for d in ws.docs:
            s = d.state
            print("%s: %s, %s pages, compiled %s (%ss)" % (s.get("main"), s.get("status"), s.get("pages"),
                                                          s.get("compiled_at"), s.get("seconds")))
            for e in s.get("errors") or []:
                print("  error %s:%s  %s" % (e.get("file"), e.get("line"), e.get("message")))
    elif a.cmd == "inbox":
        print(format_inbox(ws, ws.load(), include_open=a.all), end="")
        edits = format_edits(ws, mark_shown=True, again=a.edits)
        if edits:
            print("\n" + edits, end="")
    elif a.cmd == "done":
        patch = {"status": "done"}
        if a.reply is not None:
            patch["reply"] = a.reply
        c = ws.update_comment(a.id, patch)
        ws.write_inbox()
        print("marked #%d done" % a.id if c else "no comment #%d" % a.id)


if __name__ == "__main__":
    main()
