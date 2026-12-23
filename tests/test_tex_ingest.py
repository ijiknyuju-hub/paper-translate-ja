#!/usr/bin/env python3
"""Regression tests for TeX ingestion and legacy-name compatibility."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent / "scripts"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from arxiv_tex_ingest import ingest_tex_to_paper
from paper_ir import is_reference_stem, load_paper_document
from verify_v2 import verify_paper

TEX = r"""\documentclass{article}
\newtheorem{lemma}{Lemma}[section]
\newcommand{\ClH}{\mathcal{H}}
\newcommand{\NS}[1]{#1^{\mathrm{NS}}}
\def\abstract{This is a sufficiently long abstract written with the macro style used by some journals today.}
\begin{document}
\section{Model}\label{sec:m}
\begin{lemma}\label{lem:a}
Inside the lemma we have
\begin{align}
  x \in \ClH \label{eq:first}
\end{align}
\end{lemma}
\begin{align}
  \text{[P]} &\quad \notag
  \\
  \NS{r} &= 1 \label{eq:second}
\end{align}
See \Cref{lem:a}, \eqref{eq:first}, Section~\ref{sec:m} and Table~\ref{tab:a}.\footnote{A {nested} note.} \Halmos
\begin{table}[t]
\caption{Notation.}\label{tab:a}
\begin{tabular}{|c|c|}\hline
\multicolumn{2}{c}{Head} \\ $\ClH$ & \begin{tabular}{c} set of \\ ratios \end{tabular} \\ \hline
\end{tabular}
\end{table}
\end{document}
"""


class TexIngestTest(unittest.TestCase):
    def test_macros_numbers_refs_tables(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "main.tex").write_text(TEX, encoding="utf-8")
            paper = root / "p"
            res = ingest_tex_to_paper(root / "main.tex", paper)
            self.assertEqual(res["unresolved_refs"], [])
            self.assertTrue(res["abstract"])
            eqs = json.loads((paper / "rebuild/equations.json").read_text(encoding="utf-8"))["equations"]
            self.assertEqual(sorted(eqs), ["1", "2"])
            self.assertIn(r"\mathcal{H}", eqs["1"])
            self.assertIn(r"r^{\mathrm{NS}}", eqs["2"])
            body = (paper / "sections/01-model.txt").read_text(encoding="utf-8")
            for want in ("1. Model", "Lemma 1.1, Equation (1), Section 1 and Table 1.[^1]", "[^1] A nested note.", "⟦TABLE:1⟧"):
                self.assertIn(want, body)
            self.assertNotIn("(Note:", body)
            self.assertNotIn("\\", body)
            struct = json.loads((paper / "meta/structure.json").read_text(encoding="utf-8"))["paragraphs"]
            self.assertIn({"kind": "footnote", "num": "1"}, struct.values())
            rows = (paper / "rebuild/tables/table-1.tsv").read_text(encoding="utf-8").splitlines()
            self.assertEqual(rows, ["Head\t", "$\\mathcal{H}$\tset of ratios"])

    def test_legacy_names_and_raw_latex_gate(self):
        self.assertTrue(is_reference_stem("12-refs", set()))
        with tempfile.TemporaryDirectory() as d:
            paper = Path(d)
            for sub in ("ja/parts", "sections", "rebuild/tables", "rebuild/tables-ja"):
                (paper / sub).mkdir(parents=True)
            (paper / "rebuild/tables/table1.tsv").write_text("a\tb\n", encoding="utf-8")
            (paper / "rebuild/tables-ja/table1.tsv").write_text("甲\t乙\n", encoding="utf-8")
            (paper / "ja/parts/01-a.ja.txt").write_text("⟦TABLE:1⟧\n\n\\begin{figure}\n", encoding="utf-8")
            self.assertIn("1", load_paper_document(paper).tables)
            self.assertTrue(any("unconverted LaTeX" in e for e in verify_paper(paper, strict=True)["errors"]))

    def test_nested_title(self):
        import arxiv_tex_ingest as ts
        t = (r"\title[Short]{Good and \emph{Ugly}\footnote{Dept, email: \{a, b\}@x.y {nested {deep}}}\\$ $\\}")
        self.assertEqual(ts.extract_title(t), r"Good and \emph{Ugly}")

    def test_tikz_figure_is_rendered(self):
        import platform_config
        import arxiv_tex_ingest as ts
        lua = platform_config.resolve_lualatex_bin()
        tex = (r"\documentclass{article}\usepackage{tikz}\newcommand{\Lab}{X}\begin{document}\section{A}"
               "\n\n" r"\begin{figure}\hspace{1cm}\begin{tikzpicture}\draw (0,0) -- (3,1) node {$\Lab$};"
               r"\end{tikzpicture}\caption{Tree.}\end{figure}" "\n" r"\end{document}")
        self.assertEqual(len(ts.find_tikzpictures(tex)), 1)
        if lua is None:
            self.skipTest("no LaTeX engine")
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "main.tex").write_text(tex, encoding="utf-8")
            res = ingest_tex_to_paper(Path(d) / "main.tex", Path(d) / "p")
            self.assertEqual(res["warnings"], [])
            self.assertGreater((Path(d) / "p/figures/fig-1.png").stat().st_size, 500)

    def test_roman_captions_and_prose(self):
        from math_extract_v2 import CAPTION_EN
        from paper_ir import CAPTION_JA
        for cap in ("TABLE I", "Table II: Results", "Figure 3. Flow", "Fig. 2", "Table IV Summary of data"):
            self.assertTrue(CAPTION_EN.match(cap), cap)
        for prose in ("Figure 1 characterizes the set", "Fig. 2 illustrates this", "Table 1 shows that",
                      "Figure 1.2 shows it", "Table in the appendix"):
            self.assertIsNone(CAPTION_EN.match(prose), prose)
            self.assertIsNone(CAPTION_JA.match(prose), prose)
        for cap, key in (("表 I", "I"), ("表 II：結果", "II"), ("表 III 要約", "III")):
            self.assertEqual(CAPTION_JA.match(cap).group(1), key)

    def test_reference_bracket_and_bold_cell(self):
        import render_latex as rl
        with tempfile.TemporaryDirectory() as d:
            paper = Path(d)
            for sub in ("ja/parts", "rebuild/tables", "rebuild/tables-ja"):
                (paper / sub).mkdir(parents=True)
            (paper / "rebuild/tables/table-1.tsv").write_text("a\tb\n1\t2\n", encoding="utf-8")
            (paper / "rebuild/tables-ja/table-1.tsv").write_text("甲\t乙\n**1**\t2\n", encoding="utf-8")
            (paper / "ja/parts/01-a.ja.txt").write_text("本文です。\n\n⟦TABLE:1⟧\n", encoding="utf-8")
            (paper / "ja/parts/99-references.ja.txt").write_text("[1] N. Agatz, Title, 2012.\n", encoding="utf-8")
            out = rl.render_latex_document(load_paper_document(paper))
            self.assertIn(r"\item\relax [1] N. Agatz", out)
            self.assertIn(r"\textbf{1}", out)

    def test_table_numeric_literal_is_warning_math_is_error(self):
        import plamo_translate as pt

        class Server:
            backend_kind, model_id, identity, calls = "official_api", "m", {}, []
            reply = ""

            def translate_raw(self, text, **_kw):
                return self.reply, None

        with tempfile.TemporaryDirectory() as d:
            en, ja = Path(d) / "table-1.tsv", Path(d) / "ja/table-1.tsv"
            en.write_text("Cost of $60–100,000 per year\n", encoding="utf-8")
            server = Server()
            server.reply = "年間60,000～100,000ドルの費用"
            pt.translate_tsv_table(server, en, ja, [], {})
            meta = json.loads(Path(str(ja) + ".meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["missing_numeric_literals"])
            en.write_text("Value of ⟦IM:0001⟧ for riders\n", encoding="utf-8")
            server.reply = "利用者の値"
            with self.assertRaises(RuntimeError):
                pt.translate_tsv_table(server, en, Path(d) / "ja/table-2.tsv", [], {})

    def test_author_citation(self):
        import arxiv_tex_ingest as ts
        a = r"""\author{Takara Sakai\thanks{Tohoku University}, Takashi Akamatsu, \\ Koki Satsukawa \\ Tohoku University}
\date{March 2024}"""
        self.assertEqual(ts.build_citation(a), "Takara Sakai, Takashi Akamatsu, Koki Satsukawa (2024)")
        b = r"\ARTICLEAUTHORS{\AUTHOR{Ann Lee}\AFF{MIT, \EMAIL{a@b.c}} \AUTHOR{Bo Chen}\AFF{X}}"
        self.assertEqual(ts.build_citation(b, "lee_2023_model"), "Ann Lee, Bo Chen (2023)")
        c = r"\author{Ann Lee \\ University of X \and Bo Chen \\ Y Institute}\date{\today}"
        self.assertEqual(ts.build_citation(c), "Ann Lee, Bo Chen")


class TexReviewFixTest(unittest.TestCase):
    def test_shared_counters_subequations_comments(self):
        src = r"""\documentclass{article}
\newtheorem{theorem}{Theorem}
\newtheorem{Lemma}[theorem]{Lemma}
\newtheorem{thm2}[theorem]{Claim}
\begin{document}
\section{One}
\begin{theorem}\label{a}First.\end{theorem}
\begin{Lemma}\label{b}Second.\end{Lemma}
\begin{thm2}\label{c}Third.\end{thm2}
See Lemma~\ref{b} and Claim~\ref{c}.\\% hidden remark
\begin{subequations}\label{sys}
\begin{align} x &= 1 \label{s1} \\ y &= 2 \end{align}
\end{subequations}
\begin{flalign} z = 3 \end{flalign}
\begin{alignat}{2} w &= 4 \end{alignat}
Refer to \eqref{s1} and \eqref{sys}.
\end{document}
"""
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "m.tex"
            main.write_text(src, encoding="utf-8")
            paper = Path(tmp) / "p"
            res = ingest_tex_to_paper(main, paper)
            text = "".join(f.read_text(encoding="utf-8") for f in (paper / "sections").glob("*.txt"))
            eqs = json.loads((paper / "rebuild/equations.json").read_text(encoding="utf-8"))["equations"]
        self.assertEqual(res["unresolved_refs"], [])
        for wanted in ("定理 1.", "補題 2.", "主張 3.", "Lemma~2", "Claim~3"):
            self.assertIn(wanted.replace("~", " "), text.replace("~", " "))
        self.assertNotIn("hidden remark", text)
        self.assertEqual(list(eqs), ["1a-1b", "2", "3"])

    def test_unsafe_math_is_refused(self):
        for body in (r"$\^^64irectlua{x}$", r"$\directlua{os.exit()}$", r"\[ \input{/etc/passwd} \]"):
            with tempfile.TemporaryDirectory() as tmp:
                main = Path(tmp) / "m.tex"
                main.write_text("\\documentclass{article}\\begin{document}\\section{A} " + body + r"\end{document}",
                                encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    ingest_tex_to_paper(main, Path(tmp) / "p")


if __name__ == "__main__":
    unittest.main()
