---
name: paper-ja
description: 学術論文（PDFまたはTeX）をPLaMo 3 Translate（APIまたはローカル8B）で日本語に全訳し、数式照合・意味監査を経てLuaLaTeX組版PDFとMarkdownノートを生成する。論文の全訳、既存訳の再組版、環境診断（doctor）で使う。
---

# 論文全訳・組版スキル

英語の数理・交通・OR・理工系論文を全文和訳し、学術組版 PDF（`paper.ja.pdf`）と Obsidian 互換 Markdown ノート（`paper.ja.md`・`notes.md`）を出力する。既定の出力先は `$PAPER_JA_VAULT_DIR/<id>/`（未設定なら `~/Documents/Obsidian Vault/papers/<id>/`）で、任意のフォルダへ出すときは `--out <出力先>` を渡す。要約・抄訳・命題や付録の省略は行わない。

- `$S`：このスキルの `scripts` フォルダ
- `$P`：論文ごとの作業フォルダ（例：`./work/<id>`）
- 呼び出しは `uv run --script "$S/paper_ja.py"` を基本とする（PEP 723 メタデータにより Python 3.11・`pymupdf`・`pillow` が自動解決される）。`uv` がない環境のみ、Python 3.11 以上（`$PY`）で `$PY "$S/paper_ja.py"` を実行する。

査読中の未公開原稿など外部へ送信できない論文は、完全ローカル処理（`--backend local` のみ）で扱う。`--backend local` を指定していても、`--auto-glossary`（論文抜粋を外部 LLM CLI へ送信）、`auto-fill` / `audit-math`（原典ページ画像を送信）、`audit`（英日本文を送信）、`check-arxiv`（表題等を arXiv API へ照会）は外部送信を行うため、完全ローカル処理にする場合はこれらを付けないこと。

## 0. 初回診断と環境セットアップ（新しい PC・初回のみ）

最初に `doctor` を実行し、`[NG]` が出た項目だけを揃える。

```bash
uv run --script "$S/paper_ja.py" doctor
```

| 項目 | セットアップ手順 |
|---|---|
| `uv` / Python 依存 | `uv` を導入すれば `uv run --script "$S/paper_ja.py"` が `pymupdf`・`pillow` を自動導入する（`uv` を使わない環境のみ `$PY -m pip install pymupdf pillow`） |
| TinyTeX（LuaLaTeX） | macOS / Linux：`curl -fsSL https://yihui.org/tinytex/install-bin-unix.sh \| sh`<br>Windows（PowerShell）：`powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://tinytex.yihui.org/install-bin-windows.ps1 \| iex"`<br>導入後、`doctor` が示す `tlmgr install ...` を実行し、`uv run --script "$S/paper_ja.py" doctor --compile-check` で初回フォントキャッシュを作る |
| `PLAMO_API_KEY` | 環境変数または OS 資格情報ストアに登録する（コマンド引数・ログ・共有ファイルにキー値を書かない）。<br>macOS：`security add-generic-password -a "$USER" -s PLAMO_API_KEY -w`<br>Windows：システムの「環境変数」→ ユーザー環境変数に `PLAMO_API_KEY` を追加 |
| `PAPER_JA_VAULT_DIR` | Obsidian Vault 内の出力先フォルダの絶対パス（未設定時は `~/Documents/Obsidian Vault/papers`、Windows の OneDrive Documents も自動探索。Obsidian を使わない場合は `translate` / `build` に `--out <出力先>` を渡す） |
| 監査 CLI とモデル設定 | 契約中の CLI（`claude`、`agy`、`gemini`、`codex` のいずれか1つ以上）にログインし、`~/.config/paper-ja/settings.json` の `models` にその環境で実際に呼べるモデルを工程別（`auto_fill`、`audit_math`、`auto_glossary`、`audit_primary`、`audit_verifier`）に固定する（優先順の候補リストと推論強度 `effort` も書ける。書式は [references/audit-and-errata.md](references/audit-and-errata.md)）。`ANTHROPIC_API_KEY`・`OPENAI_API_KEY` は従量課金になるため、`allow_payg_api: true` を設定しない限り自動選択では使わない。軽量モデル（`luna`、`haiku`、`flash`、`lite`、`mini`、`nano`、`helium`、`small`）は `audit-math` と `cross` 監査に使わない |
| ローカル翻訳（任意） | オフラインや機密原稿用。LM Studio 等で PLaMo 3 Translate 8B GGUF と `llama-server` を配置（非標準パスは `PLAMO_GGUF_PATH`・`PLAMO_LLAMA_SERVER`） |

完了条件：`uv run --script "$S/paper_ja.py" doctor --compile-check` が終了コード 0 を返すこと。

## 手順

### 1. 原典確認と取り込み（TeX 優先 / PDF 抽出）

1. 原典 PDF 第1頁で題名・著者・年・DOI を確かめる。上付き脚注番号（`2013¹²`）は月日ではなく脚注 `[12]` として扱う。
2. `.tex` ソースが入手できる論文は `ingest-tex` を優先する（既刊 PDF に公開 arXiv 版があるか調べる場合は `uv run --script "$S/paper_ja.py" check-arxiv <paper.pdf>`）。TeX 経路でも参照用の原典 PDF が手元にあれば、その絶対パスを `$P/SOURCE.txt` に1行書いておくと次段の式番号突合が使える。

```bash
uv run --script "$S/paper_ja.py" ingest-tex <main.tex> "$P"
# PDF のみの場合
uv run --script "$S/paper_ja.py" extract <paper.pdf> "$P/_scratch/draft"
```

3. PDF 経路では `extract` 直後に `uv run --script "$S/paper_ja.py" auto-fill "$P/_scratch/draft"` で未解決候補と番号付き式を1パス自動下書き充填できる。続けて `$P/_scratch/draft/sheets/*.png` と原典ページを見て残余箇所と次の3ファイルを整えてから `apply` を実行する（`apply` は `$P/SOURCE.txt` が未作成なら原典 PDF パスを自動記録する）。数式内の短い英語条件句（`\text{if }`、`\text{otherwise}`、`\text{for all }` 等）は数式 JSON に英語のまま転記する。
   - `math-map.json`：`math-map.template.json` を写し、`latex: null` を埋める（通常文字は `false`、抽出ゴミ断片は `"drop"`）。
   - `equations.json`：`equations.template.json` を写し、全番号付き式を埋める。
   - `split.json`：`split.template.json` から著者所属や文途中の誤分割を除き、`00-front`・本物の章見出し・`99-references` だけを残す。

```bash
uv run --script "$S/paper_ja.py" apply "$P/_scratch/draft" "$P" \
  --map "$P/_scratch/draft/math-map.json" \
  --equations "$P/_scratch/draft/equations.json" \
  --sections "$P/_scratch/draft/split.json" \
  --title "<邦題>" --citation "<書誌>"
```

4. 図表を揃える：表は `$P/rebuild/tables/table-<k>.tsv`、図は `$P/figures/fig-<k>.png` に置き、`$P/sections/*.txt` 内の表本体を単独段落 `⟦TABLE:k⟧` に、図の挿入位置を単独段落 `⟦FIG:k⟧` に替える。主要術語や図中の英語略語は `$P/rebuild/glossary.json` に登録できる（自動生成を使う場合は手順3の `--auto-glossary` に任せてよい）。

完了条件：`ingest-tex` または `apply` がエラーなく完了し、すべての図表ファイルに対応する `⟦TABLE:k⟧`・`⟦FIG:k⟧` が `sections/` に置かれていること。

### 2. 数式の原典照合（翻訳の前に実行）

```bash
uv run --script "$S/paper_ja.py" audit-math "$P"
```

- PDF 経路：`claude` が 220dpi 原典ページ画像と全数式を照合し、転記誤りを自動修正・LuaLaTeX 構文検査して `meta/math_audit.json` に記録する。`settings.json` の `models.audit_math` があればそれを使い、未設定時は1社契約環境で `claude-sonnet-5-6`、2社以上環境や `--model claude-opus-5-6` 明示時は `claude-opus-5-6` を使う。候補リストがあれば、最初の呼び出しが枠切れ・未ログインだったときだけ次の非軽量 Claude モデルに替える（`claude` 未契約環境での手動照合手順は [references/audit-and-errata.md](references/audit-and-errata.md) を参照）。
- TeX 経路：モデルを呼ばず、`equations.json` の式番号と `$P/SOURCE.txt` の原典 PDF を突き合わせる。
- 終了コードが 0 以外のときは `$P/_scratch/math-audit/report.json` の `unresolved`・`unlocated` を原典で確かめて修正し、再実行する。`source_erratum_suspects` は原論文側の誤植疑いのため勝手に書き換えず記録に残す。

完了条件：`audit-math` が終了コード 0。

### 3. PLaMo 自動翻訳・機械検証・組版ビルド

```bash
uv run --script "$S/paper_ja.py" translate "$P" --backend api --jobs 4 --auto-glossary
# Obsidian を使わず任意フォルダへ出す場合：--out ./output/<id>
# 手修正を採るとき（章 stem または表 table-1 等）：uv run --script "$S/paper_ja.py" adopt "$P" <stem|table-k> --reason "<理由>"
# 既存訳の再組版のみ：uv run --script "$S/paper_ja.py" build "$P" --overwrite-edits
```

- `--backend`：`api` は PLaMo 公式 API（`--jobs 4` 並列）、`local` は手元の GGUF、`auto` はローカル GGUF が揃えば `local`、なければ `api`。無料試用モデル `plamo-3.0-translate-trial` は `2027-01-31` 終了予定のため、終了後は有料データ非保持プランで環境変数 `PLAMO_API_MODEL=plamo-3.0-translate` を設定するか `--backend local` を使う（モデル名やバックエンドを切り替えても既存の未編集訳はキャッシュが効き再翻訳されない）。
- `--auto-glossary`：`$P/rebuild/glossary.json` が未作成のとき、全章の層化抜粋と頻出複合語候補から原文実在フィルタつきの用語集を自動生成する。大文字略語（`VOT`, `RP`, `SAV` 等）は図表の英語ラベルと対応付けられるよう本文では略語のまま維持し、`label_ja` / `expansion_en` からノート冒頭および PDF 末尾の「略語・英語表記一覧」を自動生成する。
- `build` は `verify` エラーがある場合に停止する（強制出力が必要なときだけ `--allow-verify-errors` を渡す）。

完了条件：`verify "$P" --strict` と LuaLaTeX 組版がともに `ok: true` で、出力先に `paper.ja.pdf` と `paper.ja.md` が生成されていること（この時点の `reader_trust` は `machine_checked` または `ai_checked`）。

### 4. 訳文監査・信頼度スタンプ

```bash
uv run --script "$S/paper_ja.py" audit "$P" --stamp
uv run --script "$S/paper_ja.py" build "$P" --overwrite-edits
```

- `settings.json` の `models` があればその固定設定を使い、設定先 CLI が未ログインや枠切れのときは、候補リストに書いた次の候補だけを冒頭の疎通確認で試し、適格な候補がなければ停止する（`cross` では軽量モデルと1次監査と同じ会社の検証モデルを候補から外す）。推論強度は `--effort`・`--verifier-effort` でも指定できる。未設定時は `--mode auto`（既定）で2社以上ログイン済みなら異社クロス検証 `cross`（数式照合と合わせて `reader_trust: high`）、1社のみなら `claude-sonnet-5-6` 既定の独立2パス検証 `single`（`reader_trust: ai_checked`）を選ぶ。
- T3 Code などサブエージェント委譲ツールを持つ環境では、単体 CLI の代わりに `audit "$P" --emit-verify` で1次監査と盲検パック出力を行い、別会社モデルへ非同期委譲した応答 JSON を `audit "$P" --apply-verify <reply.json> --verifier-llm <llm> --verifier-model <model> --stamp` で採点・スタンプできる（手順は [references/audit-and-errata.md](references/audit-and-errata.md)）。工程ごとに必要な能力と委譲の可否は [references/stage-requirements.json](references/stage-requirements.json) にある。
- `audit` が終了コード 0 以外のとき、または原論文自体に数式の誤植・不整合が見つかったときは [references/audit-and-errata.md](references/audit-and-errata.md) に従う。

完了条件：`audit` が終了コード 0 で、最終 `build` 後の `paper.ja.md` が環境に応じた目標信頼度（2社環境は `high`、1社環境は `ai_checked`）になっていること。
