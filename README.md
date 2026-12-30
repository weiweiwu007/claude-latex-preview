# LaTeX side preview for Claude Code

An Overleaf-style preview that sits beside your chat with Claude. It compiles your LaTeX on every change and
shows the real PDF. You select text, or draw a box over a plot, an equation or a table, write what should
change, and press **Send to Claude**. Claude gets your comment together with the matching source line and a
picture of the marked area, edits the `.tex`, and replies under your comment.

- A source editor next to the PDF, for the changes you would rather type yourself: it saves as you type, the PDF
  rebuilds, and Claude is told what you changed. You can comment on the LaTeX source there as well.
- Works with any LaTeX project: papers, theses, CVs, Beamer slides.
- Several documents at once (a paper and its supplement), one tab each.
- LaTeX errors are shown with file and line while the last good PDF stays on screen.
- Light and dark mode: it follows your device, and a button in the top bar switches it.
- One Python file and one HTML file. Standard library only. The server listens on your own machine only.

## Install with one prompt

Paste this into Claude Code (the Code tab of the Claude desktop app works best, because the PDF then opens in
the side pane):

```
Install the LaTeX side preview from https://github.com/weiweiwu007/claude-latex-preview: clone it, read install.sh, run it, then open the preview for the LaTeX document in this folder.
```

After that, in any LaTeX project, just say **"open up the preview"**.

## Install by hand

```bash
git clone https://github.com/weiweiwu007/claude-latex-preview.git
```

```bash
bash claude-latex-preview/install.sh
```

The script copies two things into `~/.claude` and does nothing else:

| What | Where |
|---|---|
| The tool (`server.py`, `viewer.html`, and PDF.js in `vendor/`) | `~/.claude/tools/latex-preview/` |
| The skill that tells Claude how to use it | `~/.claude/skills/latex-preview/SKILL.md` |

Run it again to update. To remove the preview, delete those two folders.

## What you need

- Claude Code. In the desktop app the preview opens in the side Browser pane; in a terminal or an IDE Claude
  starts the server and you open `http://localhost:8931` in your browser.
- Python 3.
- `latexmk` and `synctex`. Both come with [MacTeX](https://tug.org/mactex/) on macOS and with TeX Live on Linux.
- macOS or Linux. Windows has not been tried.

## How to use it

1. Open your LaTeX project in Claude Code and say "open up the preview".
2. Read the PDF. To ask for a change:
   - **Text:** select it and press the **Comment** button that appears.
   - **Anything else** (a figure, an equation, a table, empty space): switch to **Box**, or hold Option, and drag.
   - **The LaTeX source:** press **Source**, select text in the editor and press **Comment** there.
3. Press **Send to Claude**. Claude makes the changes; the PDF refreshes by itself.

### Edit the source yourself

Press **Source** to open the LaTeX files next to the PDF (beside it in a wide pane, under it in a narrow one; drag
the divider to resize). Pick a file and type. The file is saved after a short pause and the PDF rebuilds.

| To | Do |
|---|---|
| Open the source of something in the PDF | Select the text and press **Edit source**, or Cmd/Ctrl+click on the page |
| See where a source line is in the PDF | **Show in PDF**, or Cmd/Ctrl+Enter |
| Find in the file | Cmd/Ctrl+F, then Enter / Shift+Enter |
| Comment lines out or back in | Cmd/Ctrl+/ |
| Indent, unindent | Tab, Shift+Tab |
| Jump to a LaTeX error | Click the error |
| Comment on the source for Claude | Select text and press **Comment** (next to the selection, or in the editor's bar; Cmd/Ctrl+Alt+M). With nothing selected the comment is on the cursor's line |

Claude and you can work on the same file. A change Claude makes appears in your editor at once, with the changed
lines flashing. If you were typing in another place of that file, the two are merged; if it was the same place,
you choose which version to keep. Claude sees what you changed the next time it reads your comments.

A comment on the source marks its passage in the editor (yellow until sent, then blue) with its number in the right
margin, and stays on that text while you or Claude edit the file. Claude gets the file, the line and the selected
text. Click the number, or the comment in the list, to jump between the two.

The editor opens LaTeX text files only (`.tex`, `.bib`, `.sty`, `.cls` and the like) inside your project, and
answers only its own page. Start the server with `--no-edit` to leave the editor out.

Optional: to make Claude use the preview every time you touch LaTeX, add a line such as
"Whenever we write or edit LaTeX, use the `latex-preview` skill before the first edit" to `~/.claude/CLAUDE.md`.

## Try it without your own document

```bash
python3 ~/.claude/tools/latex-preview/server.py serve --root claude-latex-preview/example --main sample.tex
```

Then open `http://localhost:8931`.

## Where things are stored

Everything the preview writes for a project goes into `<project>/.latex-preview/` (build files, your comments,
pictures of the marked areas, and what a file said before you edited it). The only other thing it writes is a
LaTeX file that you save in the source editor. Add `.latex-preview/` to your `.gitignore`. By default the compiled PDF is also
copied next to the `.tex` file; pass `--no-copy` to turn that off.

## Commands

```
server.py serve  --root <project> --main <file.tex> [more.tex ...] [--port 8931] [--engine xelatex|lualatex|pdflatex] [--no-copy] [--no-edit]
server.py status --root <project>
server.py inbox  --root <project> [--all] [--edits]
server.py done <id> --root <project> --reply "what changed"
```

## License

MIT. The copy of [PDF.js](https://mozilla.github.io/pdf.js/) 3.11.174 in `tool/vendor/` is Mozilla's, under the Apache 2.0
license (`tool/vendor/LICENSE-pdfjs.txt`).
