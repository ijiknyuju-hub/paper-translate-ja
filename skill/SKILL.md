---
name: paper-translate-ja
description: 英語の学術論文（PDFまたはTeX）を省略なく日本語に全訳し、LuaLaTeX組版PDFとMarkdownノートを生成する。論文の全訳、既存訳の再組版、セットアップ確認（doctor）で使う。
---

# 論文全訳・日本語組版スキル

英語の数理・理工系・社会科学論文を全文和訳し，日本語学術組版 PDF（`paper.ja.pdf`・既定は全角句読点「，．」）と通読用 Markdown（`paper.ja.md`・`notes.md`）を指定の出力フォルダへ生成する．要約・抄訳・命題や付録の省略は行わない．

- `$S`：このスキルに同梱の `scripts/`（例：`~/.claude/skills/paper-translate-ja/scripts` またはリポジトリの `scripts/`）
- `$P`：任意の論文作業フォルダ（利用者が指定したパス．未指定なら `./work/<paper-id>` などを作って使う）
- `$PY`：任意フォルダからそのまま動く `uv run --python 3.11 --with pymupdf --with pillow --with pylatexenc python`（リポジトリのルートにいる場合は `uv run python` でも可）

初回や環境エラー時は先に `$PY $S/paper_translate_ja.py doctor --smoke-pdf` を実行する．

## 手順

### 1. 原典確認と抽出・適用

1. 原典 PDF 第1頁を目視し，意図した論文と題名・著者・年・DOI が一致することを確かめて `$P/SOURCE.txt` に絶対パスを書く．上付き脚注番号（`2013¹²`）は月日ではなく脚注 `[12]` として扱う．
2. `.tex` ソースが取れるなら `ingest-tex` を優先し，PDF のみなら `extract` を実行する．

```bash
$PY $S/paper_translate_ja.py ingest-tex <main.tex> $P
# または PDF のみの場合
$PY $S/paper_translate_ja.py extract <paper.pdf> $P/_scratch/draft
```

3. PDF 経路では `$P/_scratch/draft/sheets/*.png` を目視し，次を揃えてから `apply` を実行する．
   - `math-map.json`：`math-map.template.json` を写し，`latex: null` の項目を埋める（式でない通常文字は `false`，不要な抽出ゴミ断片は `"drop"`）．
   - `equations.json`：`equations.template.json` を写し，全番号付き式を埋める．
   - `split.json`：`split.template.json` から著者所属や文途中の誤分割を除き，`00-front`・本物の章見出し・`99-references` だけを残す．
   - `--title` と `--citation`：邦題と書誌文字列を渡す．

```bash
$PY $S/paper_translate_ja.py apply $P/_scratch/draft $P \
  --map $P/_scratch/draft/math-map.json --equations $P/_scratch/draft/equations.json \
  --sections $P/_scratch/draft/split.json --title "<邦題>" --citation "<書誌>"
```

4. 図表と用語集を揃える：表は `$P/rebuild/tables/table-<k>.tsv`，図は `$P/figures/fig-<k>.png` に置き，`$P/sections/*.txt` 内の表本体を単独段落 `⟦TABLE:k⟧` に，図の挿入位置を単独段落 `⟦FIG:k⟧` に替える．主要術語は `$P/rebuild/glossary.json`（`{"terms": {"en": "ja"}}` 形式）に登録する．

完了条件：`apply` がエラーなく完了し，すべての図表ファイルに対応する `⟦TABLE:k⟧`・`⟦FIG:k⟧` が `sections/` に置かれていること．

### 2. 翻訳・機械検証・組版ビルド

環境に応じて **方法 A（PLaMo 自動翻訳）** または **方法 B（AI 直接翻訳）** のどちらかを使う．出力先は `--out <任意フォルダ>`（未指定時は `$P/output`），Obsidian 連携時は `--obsidian-vault <Vault/papers>` を渡す．句読点を「、。」にしたいときだけ `--punctuation ja` を付ける．

#### 方法 A：PLaMo 3 Translate（ローカル 8B/2B または公式 API）

```bash
$PY $S/paper_translate_ja.py translate $P --out <出力フォルダ>
# ローカル 2B を使うとき：--backend local --size 2b
# 公式 API を使うとき：--backend api（環境変数 PLAMO_API_KEY が必要）
```

#### 方法 B：Claude など現在の AI 自身が直接翻訳する（PLaMo 不要）

1. `verbatim_parts`（参考文献）以外の各 `$P/sections/<stem>.txt` を段落数・プレースホルダ `⟦IM:...⟧` / `⟦EQ:...⟧` / `⟦TABLE:...⟧` / `⟦FIG:...⟧` を完全に保ったまま日本語へ全訳し，`$P/ja/parts/<stem>.ja.txt` に書く（参考文献はそのままコピー）．表があれば `$P/rebuild/tables/table-<k>.tsv` を訳して `$P/rebuild/tables-ja/table-<k>.tsv` に書く（`$...$` 数式セルは改変しない）．
2. 訳した各パートと表を `adopt` で整合検証・登録し，`verify --strict` と `build` を実行する．

```bash
$PY $S/paper_translate_ja.py adopt $P <stem> --reason "AI direct translation"
$PY $S/paper_translate_ja.py adopt $P table-1 --reason "AI direct table translation"
$PY $S/paper_translate_ja.py verify $P --strict
$PY $S/paper_translate_ja.py build $P --out <出力フォルダ> --overwrite-edits
```

完了条件：`verify $P --strict` と LuaLaTeX 組版がともに `ok: true`（文字欠落 0 件）で，出力フォルダに `paper.ja.pdf` と `paper.ja.md` が生成されていること（この時点の `reader_trust` は `machine_checked`）．

### 3. 独立監査と原論文 errata

研究引用向けに `reader_trust: high` へ昇格させるとき，または原論文に式の誤植・不整合が見つかったときは，[references/audit-and-errata.md](references/audit-and-errata.md) に従う．
