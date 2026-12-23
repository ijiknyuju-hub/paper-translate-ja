#!/usr/bin/env python3
"""Unit tests for exp6 fixes: A1 (Windows setup), A2 (TeX ingest), B1 (stratified glossary), A6 & B6 (docs)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
_SCRIPTS = _REPO_ROOT / "scripts"
for _p in (_HERE, _SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import arxiv_tex_ingest as tex_ingest  # noqa: E402
import auto_glossary  # noqa: E402
import paper_ir  # noqa: E402
import render_latex  # noqa: E402
import render_obsidian  # noqa: E402


TEX_MIN_LIKE = r"""\documentclass{article}
\usepackage{amsmath,comment,threeparttable,algorithm,algorithmic}
\title{Test}\author{A. Author}
\begin{document}
\maketitle
\begin{abstract}We study a simple model of demand.\end{abstract}
\section{Intro}
Visible paragraph one about the model.

\begin{comment}
SECRETDRAFT SECRET WITHDRAWN CLAIM this claim was withdrawn by the authors.
\end{comment}

\iffalse
OLDPROOF DRAFT ONLY SENTENCE the old proof is wrong.
\iftrue
NESTED HIDDEN LINE
\fi
STILL HIDDEN
\fi

\iffalse
DISCARDED BRANCH
\else
KEPT ELSE BRANCH paragraph.
\fi

Visible paragraph two about the model. Use \verb|a_b%c| to see. Also \verb+\alpha+ works.
Authors like Erd\H{o}s, S{\o}ren, Stra{\ss}e, \L\'ukasz, \AE sop, \oe uvre, and \AA ngstr\"om appear.

\begin{table}\caption{Estimates}\begin{threeparttable}
\begin{tabular}{lc}\hline Variable & Value\\\hline Cost\footnote{CELLNOTE in dollars.} & 1.2 \\ \hline\end{tabular}
\begin{tablenotes}\item TABLENOTE Standard errors in parentheses.\end{tablenotes}
\end{threeparttable}\end{table}

The following holds:
\begin{equation}\tag{$\star$}\label{eq:star} x = y + 1 \end{equation}
See \eqref{eq:star}.

\begin{algorithm}\caption{Greedy method}\label{alg:greedy}\begin{algorithmic}\STATE Set $x=0$. \WHILE{$x<10$} \STATE Increase $x$. \ENDWHILE\end{algorithmic}\end{algorithm}
See Algorithm~\ref{alg:greedy}.
\end{document}
"""


class SetupPs1Test(unittest.TestCase):
    def test_tinytex_official_installer_and_non_ascii_fallback(self):
        ps1_path = _REPO_ROOT / "setup/setup.ps1"
        raw = ps1_path.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM must be preserved for PowerShell 5.1")
        text = raw.decode("utf-8-sig")

        # No broken 404 zip URL and no unsafe recursive delete of $tinyTexDir
        self.assertNotIn("TinyTeX-1.zip", text)
        self.assertNotIn("Remove-Item -Recurse -Force $tinyTexDir", text)

        # Official installer download & execution
        self.assertIn("https://tinytex.yihui.org/install-bin-windows.ps1", text)
        self.assertIn('Join-Path $env:TEMP "install-tinytex-paper-ja.ps1"', text)
        self.assertIn("Invoke-WebRequest", text)
        self.assertIn("-UseBasicParsing", text)
        self.assertIn('& powershell -NoProfile -ExecutionPolicy Bypass -File $installerPs1', text)
        self.assertIn('$env:TINYTEX_DIR = $tinyTexParent', text)
        self.assertIn('$env:TINYTEX_INSTALLER = "TinyTeX-1"', text)

        # Printable-ASCII check (rejects spaces and non-ASCII such as Japanese usernames)
        self.assertIn("$env:APPDATA -notmatch '^[!-~]+$'", text)
        self.assertIn("$env:LOCALAPPDATA -match '^[!-~]+$'", text)
        self.assertIn("Test-DirWritable", text)
        self.assertIn('$programDataDir', text)
        self.assertIn('"C:\\"', text)


class TexIngestA2Test(unittest.TestCase):
    def test_tex_min_comments_tablenotes_cell_footnote_tag_verb_algorithm_accents(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            main_tex = root / "main.tex"
            main_tex.write_text(TEX_MIN_LIKE, encoding="utf-8")
            paper = root / "paper"

            res = tex_ingest.ingest_tex_to_paper(main_tex, paper)
            self.assertEqual(res["unresolved_refs"], [])
            self.assertEqual(res["warnings"], [])

            sec = (paper / "sections/01-intro.txt").read_text(encoding="utf-8")
            tsv = (paper / "rebuild/tables/table-1.tsv").read_text(encoding="utf-8")
            eqs = json.loads((paper / "rebuild/equations.json").read_text(encoding="utf-8"))["equations"]
            struct = json.loads((paper / "meta/structure.json").read_text(encoding="utf-8"))["paragraphs"]

            # 1. Comments and \iffalse stripped; \else branch kept
            for forbidden in ("SECRETDRAFT", "SECRET WITHDRAWN CLAIM", "OLDPROOF", "DRAFT ONLY SENTENCE", "NESTED HIDDEN", "DISCARDED BRANCH"):
                self.assertNotIn(forbidden, sec)
            self.assertIn("KEPT ELSE BRANCH paragraph.", sec)
            self.assertIn("Visible paragraph one about the model.", sec)
            self.assertIn("Visible paragraph two about the model.", sec)

            # 2. \verb|a_b%c| preserves rest of line and renders cleanly in backticks
            self.assertIn("Use `a_b%c` to see. Also `\\alpha` works.", sec)

            # 3. European accents
            for name in ("Erdős", "Søren", "Straße", "Łúkasz", "Æsop", "œuvre", "Ångström"):
                self.assertIn(name, sec)

            # 4. tablenotes and table-cell footnote both survive
            self.assertIn("TABLENOTE Standard errors in parentheses.", sec)
            self.assertIn("Cost[^1]\t1.2", tsv)
            self.assertIn("[^1] CELLNOTE in dollars.", sec)
            self.assertIn({"kind": "footnote", "num": "1"}, struct.values())

            # 5. \tag{$\star$} normalized without nested ⟦EQ:⟦IM:...⟧⟧ corruption
            self.assertIn("star", eqs)
            self.assertEqual(eqs["star"], "x = y + 1")
            self.assertIn("⟦EQ:star⟧", sec)
            self.assertNotIn("⟦EQ:⟦IM:", sec)
            self.assertIn("See Equation (star).", sec)

            # 6. Algorithm converted cleanly without \beginalgorithm garbage
            self.assertNotIn("\\beginalgorithm", sec)
            self.assertNotIn("\\STATE", sec)
            self.assertNotIn("\\WHILE", sec)
            self.assertIn("Algorithm 1: Greedy method", sec)
            self.assertIn("while ⟦IM:", sec)
            self.assertIn("See Algorithm 1.", sec)

            # 7. Downstream IR & rendering accept normalized EQ:star and TABLE:1 cleanly
            (paper / "ja/parts").mkdir(parents=True)
            for sfile in (paper / "sections").glob("*.txt"):
                (paper / "ja/parts" / f"{sfile.stem}.ja.txt").write_text(sfile.read_text(encoding="utf-8"), encoding="utf-8")
            (paper / "rebuild/tables-ja").mkdir(parents=True)
            for tfile in (paper / "rebuild/tables").glob("*.tsv"):
                (paper / "rebuild/tables-ja" / tfile.name).write_text(tfile.read_text(encoding="utf-8"), encoding="utf-8")
            doc = paper_ir.load_paper_document(paper)
            self.assertIn("star", doc.equations)
            self.assertIn("1", doc.tables)
            tex_out = render_latex.render_latex_document(doc)
            md_out = render_obsidian.render_obsidian_markdown(doc)
            self.assertIn(r"\tag{star}", tex_out)
            self.assertIn(r"\tag{star}", md_out)

    def test_lists_quotes_subfile_nocite_biblatex_algorithm2e_multirow_tag_and_unknown_env(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sections").mkdir()
            (root / "sections/child.tex").write_text(
                r"""\documentclass[../main.tex]{subfiles}
\begin{document}
Included from subfile with \parencite{sm1}, \textcite{sm2}, \autocite{sm1}, and \parencites{sm1}{sm2}.
\nocite{unused}
\end{document}
""",
                encoding="utf-8",
            )
            main_tex = root / "main.tex"
            main_tex.write_text(
                r"""\documentclass{article}
\begin{document}
\section{Details}
\subfile{sections/child}

\begin{quote}
Quoted passage stays clean.
\end{quote}

\begin{description}
\item[Capacity] Maximum link flow.
\item[Delay] Queuing wait time.
\end{description}

\begin{enumerate}[label=(\roman*)]
\item First roman item.
\begin{itemize}
\item Nested bullet.
\end{itemize}
\item Second roman item.
\end{enumerate}

\begin{enumerate}
\item Plain one.
\item Plain two.
\end{enumerate}

\begin{align}
u &= v \tag{$\star$}\label{eq:mtag} \\
w &= z \notag
\end{align}
Refer to \eqref{eq:mtag}.

\begin{algorithm}[t]
\caption{Search}
\KwIn{Graph $G$}
\KwOut{Path $P$}
\For{$i=1,\dots,n$}{Update $x_i$\;}
\end{algorithm}

\begin{mysterybox}[t]
Inner text of unknown environment must survive.
\end{mysterybox}

\begin{thebibliography}{9}
\bibitem[Smith(2024)]{sm1} A. Smith. First paper. 2024.
\bibitem[Lee(2025)]{sm2} B. Lee. Second paper. 2025.
\end{thebibliography}
\end{document}
""",
                encoding="utf-8",
            )
            paper = root / "p"
            res = tex_ingest.ingest_tex_to_paper(main_tex, paper)
            sec = (paper / "sections/01-details.txt").read_text(encoding="utf-8")
            eq_raw = json.loads((paper / "rebuild/equations.json").read_text(encoding="utf-8"))

            # subfile expanded, nocite stripped, biblatex resolved
            self.assertIn("Included from subfile", sec)
            self.assertNotIn("\\subfile", sec)
            self.assertNotIn("\\nocite", sec)
            self.assertNotIn("unused", sec)
            self.assertIn("(Smith, 2024)", sec)
            self.assertIn("Lee (2025)", sec)
            self.assertIn("(Smith, 2024; Lee, 2025)", sec)

            # quote, description, roman enumerate + nested itemize, plain enumerate
            self.assertNotIn("\\beginquote", sec)
            self.assertIn("Quoted passage stays clean.", sec)
            self.assertNotIn("\\begindescription", sec)
            self.assertIn("- Capacity: Maximum link flow.", sec)
            self.assertIn("- Delay: Queuing wait time.", sec)
            self.assertIn("(i) First roman item.", sec)
            self.assertIn("  - Nested bullet.", sec)
            self.assertIn("(ii) Second roman item.", sec)
            self.assertIn("1. Plain one.", sec)
            self.assertIn("2. Plain two.", sec)

            # multi-row align \tag{$\star$}
            self.assertIn("star", eq_raw["equations"])
            self.assertEqual(eq_raw["row_tags"]["star"], ["star", ""])
            self.assertNotIn("⟦EQ:⟦IM:", sec)
            self.assertIn("Refer to Equation (star).", sec)

            # algorithm2e
            self.assertIn("Algorithm 1: Search", sec)
            self.assertIn("Input: Graph ⟦IM:", sec)
            self.assertIn("Output: Path ⟦IM:", sec)
            self.assertNotIn("\\KwIn", sec)
            self.assertNotIn("\\For", sec)

            # unknown environment warned & tags safely removed while keeping content
            self.assertIn("Inner text of unknown environment must survive.", sec)
            self.assertNotIn("\\beginmysterybox", sec)
            self.assertNotIn("\\endmysterybox", sec)
            self.assertTrue(any("mysterybox" in w for w in res["warnings"]), res["warnings"])

    def test_plain_text_special_letters_and_verb(self):
        sample = r"Use \verb|x_1%y| and \o{} \O \l \L \ss \ae \AE \oe \OE \aa \AA Erd\H{o}s."
        out = tex_ingest.plain_text(sample)
        self.assertIn("`x_1%y`", out)
        for ch in ("ø", "Ø", "ł", "Ł", "ß", "æ", "Æ", "œ", "Œ", "å", "Å", "Erdős"):
            self.assertIn(ch, out)

    def test_r1_iffalse_let_def_etoolbox_and_unclosed_failsafe(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            main_tex = root / "main.tex"
            main_tex.write_text(
                r"""\documentclass{article}
\let\ifdraft\iffalse
\let\ifalt = \iffalse
\def\myfalse{\iffalse}
\gdef\mygfalse#1{\iffalse}
\newcommand{\mycmdfalse}{\iffalse}
\renewcommand*{\myrcmd}[1][x]{\iffalse}
\begin{document}
\section{First}
Paragraph in first section survives let and def.

\iffalse
HIDDEN BLOCK WITH ETOOLBOX
\ifstrequal{a}{b}{YES}{NO}
\ifthenelse{\equal{a}{b}}{YES}{NO}
\ifdef{\foo}{YES}{NO}
\ifblank{a}{YES}{NO}
\ifbool{flag}{YES}{NO}
\iftoggle{tog}{YES}{NO}
\ifnum 1=1
NESTED REAL PRIMITIVE HIDDEN
\fi
STILL HIDDEN AFTER NESTED PRIMITIVE
\fi

\section{Second}
Paragraph in second section survives etoolbox macros inside iffalse.
\end{document}
""",
                encoding="utf-8",
            )
            paper = root / "paper"
            tex_ingest.ingest_tex_to_paper(main_tex, paper)
            sec1 = (paper / "sections/01-first.txt").read_text(encoding="utf-8")
            sec2 = (paper / "sections/02-second.txt").read_text(encoding="utf-8")
            self.assertIn("Paragraph in first section survives let and def.", sec1)
            self.assertNotIn("HIDDEN BLOCK", sec1)
            self.assertNotIn("NESTED REAL PRIMITIVE", sec1)
            self.assertNotIn("STILL HIDDEN", sec1)
            self.assertIn("Paragraph in second section survives etoolbox macros inside iffalse.", sec2)

            # Failsafe: unclosed \iffalse must NOT wipe trailing sections
            unclosed_tex = root / "unclosed.tex"
            unclosed_tex.write_text(
                r"""\documentclass{article}
\begin{document}
\section{Before}
Text before unclosed block.
\iffalse
CLOSED BLOCK
\fi
Between blocks.
\iffalse
Unclosed block without matching fi.
\section{After}
Important trailing section must not disappear.
\end{document}
""",
                encoding="utf-8",
            )
            paper2 = root / "paper2"
            tex_ingest.ingest_tex_to_paper(unclosed_tex, paper2)
            b_sec = (paper2 / "sections/01-before.txt").read_text(encoding="utf-8")
            a_sec = (paper2 / "sections/02-after.txt").read_text(encoding="utf-8")
            self.assertNotIn("CLOSED BLOCK", b_sec)
            self.assertIn("Between blocks.", b_sec)
            self.assertIn("Important trailing section must not disappear.", a_sec)


class AutoGlossaryB1Test(unittest.TestCase):
    def _build_long_paper(self, root: Path) -> None:
        (root / "sections").mkdir(parents=True)
        (root / "rebuild/tables").mkdir(parents=True)
        (root / "sections/00-front.txt").write_text(
            "Spatial Equilibrium with Flexible Commuting\n\nAbstract: We formulate a bottleneck equilibrium model of urban commuting.\n",
            encoding="utf-8",
        )
        filler = (
            "Commuters select departure times and routes across a network corridor during morning peak periods "
            "while facing congestion delays and schedule penalties at downstream bottlenecks. "
        )
        # 5 early sections totaling ~5,200 words so a 2,500-word prefix would never reach section 6
        for idx, name in enumerate(("01-intro", "02-model", "03-equilibrium", "04-welfare", "05-numerics"), 1):
            paras = [f"{idx}. Section {name}"]
            for p_i in range(10):
                paras.append(f"Paragraph {idx}.{p_i}: " + filler * 4)
            (root / "sections" / f"{name}.txt").write_text("\n\n".join(paras) + "\n", encoding="utf-8")

        # Late section starting after word ~5,000 introduces "office work zone" and "ride-hailing"
        late_paras = [
            "6. Spatial Extension",
            "In this extension, firms cluster inside the office work zone while residents occupy peripheral districts.",
            "Commuters entering the office work zone pay a distance-dependent toll and face ride-hailing surcharges.",
            "Density inside the office work zone determines land rent and ride-hailing demand across morning hours.",
            "Policy simulations show that pricing the office work zone lowers peak ride-hailing congestion sharply.",
        ]
        (root / "sections/06-extension.txt").write_text("\n\n".join(late_paras) + "\n", encoding="utf-8")
        (root / "sections/99-references.txt").write_text(
            "Vickrey, W. S. (1969). Congestion theory and transport investment. Reference-only sentinel XYZREF.\n",
            encoding="utf-8",
        )
        (root / "rebuild/tables/table-1.tsv").write_text("Symbol\tMeaning\n$t$\tDeparture time\n", encoding="utf-8")

    def test_stratified_excerpt_reaches_late_section_and_full_source_gate_passes(self):
        self.assertEqual(auto_glossary.MAX_WORDS, 7500)
        self.assertEqual(auto_glossary.MAX_TERMS, 55)

        with tempfile.TemporaryDirectory() as td:
            paper = Path(td)
            self._build_long_paper(paper)

            # Even with a tight 2,000-word budget on a >5,300-word paper, late section & frequent compounds appear
            tight = auto_glossary.collect_excerpt(paper, max_words=2000)
            self.assertLessEqual(len(tight.split()), 2000)
            self.assertIn("[Frequent multi-word candidates across full paper]", tight)
            self.assertIn("office work zone", tight.lower())
            self.assertIn("ride-hailing", tight.lower())
            self.assertIn("6. Spatial Extension", tight)
            self.assertNotIn("XYZREF", tight)

            # Default 7,500-word excerpt also includes late section and candidates
            full_excerpt = auto_glossary.collect_excerpt(paper)
            self.assertLessEqual(len(full_excerpt.split()), auto_glossary.MAX_WORDS)
            self.assertIn("office work zone", full_excerpt.lower())
            self.assertIn("6. Spatial Extension", full_excerpt)

            # Full-source verification accepts late-section quotes in a single LLM call
            fake_reply = {
                "terms": [
                    {
                        "en": "office work zone",
                        "ja": "業務地区",
                        "forbid": ["オフィス作業区域"],
                        "quote": "Density inside the office work zone determines land rent and ride-hailing demand across morning hours.",
                    },
                    {
                        "en": "ride-hailing",
                        "ja": "配車サービス",
                        "quote": "Policy simulations show that pricing the office work zone lowers peak ride-hailing congestion sharply.",
                    },
                    {
                        "en": "hallucinated concept",
                        "ja": "架空概念",
                        "quote": "This sentence does not exist anywhere in the manuscript.",
                    },
                ],
                "source_typos": [],
            }
            with mock.patch("auto_glossary.call_llm_json", return_value=fake_reply) as llm_call:
                res = auto_glossary.generate_glossary(paper, backend="claude", dry_run=True)

            self.assertEqual(llm_call.call_count, 1)
            accepted_en = [t["en"] for t in res["accepted"]]
            self.assertEqual(accepted_en, ["office work zone", "ride-hailing"])
            self.assertEqual([r["reason"] for r in res["rejected"]], ["quote_not_in_source"])


class DocsA6B6Test(unittest.TestCase):
    def test_readme_setup_for_ai_and_skill_docs(self):
        readme = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
        setup_ai = (_REPO_ROOT / "docs/setup-for-ai.md").read_text(encoding="utf-8")
        skill_md = (_REPO_ROOT / "skill/SKILL.md").read_text(encoding="utf-8")

        # A6: external transmission caveats even under --backend local
        for doc_text in (readme, skill_md):
            for tok in ("--backend local", "--auto-glossary", "auto-fill", "audit-math", "audit", "check-arxiv"):
                self.assertIn(tok, doc_text)

        # B6: Windows ZIP instructions, update & uninstall, audit-math model & build verify gate
        for tok in ("Download ZIP", "setup\\setup.bat", "install_skill.py --clean", "アンインストール", "TinyTeX", "uv"):
            self.assertIn(tok, readme)
        for tok in ("install_skill.py --clean", "アンインストール", "TinyTeX"):
            self.assertIn(tok, setup_ai)
        for doc_text in (readme, skill_md):
            self.assertIn("claude-sonnet-5-6", doc_text)
            self.assertIn("--model claude-opus-5-6", doc_text)
            self.assertIn("--allow-verify-errors", doc_text)


if __name__ == "__main__":
    unittest.main()
