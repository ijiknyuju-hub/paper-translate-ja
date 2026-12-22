# paper-translate-ja

英語の学術論文（PDF または arXiv TeX ソース）を省略なく日本語へ全訳し，日本語学術組版 PDF（LuaLaTeX・`jlreq`・原ノ味フォント）と通読用 Markdown（Obsidian 互換）を同時に生成するツールと AI エージェント向けスキルです．Windows・macOS・Linux に対応しています．

## いちばん簡単な始め方（AI 主導セットアップ）

ご自身でお使いの Claude Code（または Codex・Cursor などの AI エージェント）に，このリポジトリの URL を渡して次のように伝えてください．

```text
https://github.com/ijiknyuju-hub/paper-translate-ja を読んで，私の PC にセットアップしてください．
作業フォルダや翻訳モデル（PLaMo ローカル / PLaMo API / Claude 直接翻訳）の選び方も，私の PC 環境を見ながら案内してください．
```

> **AI エージェント向け入口**：環境構築を主導するときは，まず [docs/setup-for-ai.md](docs/setup-for-ai.md) を読んで手順どおりに進めてください．

## できること

- **PDF・TeX からの正確な抽出**：数式（インライン・番号付き本式）・見出し・定理・図・表を構造を保ったまま抽出し，一覧画像シートで数式誤認を防ぎます．
- **3つの翻訳バックエンドに対応**
  - **ローカル PLaMo 3 Translate（8B / 2B）**：手元の PC で自動起動・停止し，無料で高速に全訳します（8B はメモリ 12GB 以上推奨，2B は 8GB から動作）．
  - **PLaMo 3 Translate 公式 API**：ローカル GPU や大容量メモリがない Windows ノート PC でも数十秒で全訳できます（`PLAMO_API_KEY` を設定）．
  - **Claude / AI 直接翻訳**：PLaMo を導入せず，Claude Code 自身で全訳して同じ機械検査・組版パイプラインを通せます．
- **日本語学術論文の自動組版**：`jlreq`・原ノ味フォント・`unicode-math`・全角句読点「，．」既定（`--punctuation ja` で「、。」へ切替可）で，長い数式の自動折り返しや横長表の縦型転置を含めて PDF を組み上げます．
- **任意の作業フォルダと出力先**：作業フォルダ・出力先フォルダは毎回自由に指定でき，Obsidian Vault 連携もオプション（`--obsidian-vault` または環境変数 `PAPER_TRANSLATE_OBSIDIAN_VAULT`）で使えます．
- **抜け漏れを防ぐ機械検査と独立監査**：段落数・数式プレースホルダ・表の数式・年号・要約防止の文字数比率を `verify --strict` で検証し，別スレッドまたは別モデルによる全段落監査を通過した稿だけハッシュ束縛で `reader_trust: high` に昇格できます．

## 手動でセットアップする場合

### Windows（PowerShell / コマンドプロンプト）

1. このリポジトリをクローンするか ZIP で展開します．
2. `setup\setup.bat` をダブルクリック（または PowerShell で `powershell -ExecutionPolicy Bypass -File .\setup\setup.ps1`）を実行します．
3. Python 環境（`uv`）・軽量 TeX 環境（TinyTeX + 日本語組版パッケージ）・Claude Code スキル登録・1頁テスト PDF の組版確認まで自動で完了します．

### macOS / Linux

```bash
git clone https://github.com/ijiknyuju-hub/paper-translate-ja.git
cd paper-translate-ja
bash setup/setup.sh
```

## 使い方（セットアップ後）

セットアップが終わったら，Claude Code で次のように頼むだけです．

```text
この PDF（C:\Users\...\paper.pdf）を paper-translate-ja スキルで日本語に全訳して，
作業フォルダは C:\Users\...\translations\smith2024 にしてください．
```

CLI を直接使う場合の例（`uv run` 経由）：

```bash
# 環境診断と1頁テスト PDF の組版確認
uv run python scripts/paper_translate_ja.py doctor --smoke-pdf

# PDF から抽出 → 適用 → PLaMo 翻訳・検証・PDF/Markdown 生成
uv run python scripts/paper_translate_ja.py extract paper.pdf ./work/smith2024/_scratch/draft
uv run python scripts/paper_translate_ja.py apply ./work/smith2024/_scratch/draft ./work/smith2024 \
  --map ./work/smith2024/_scratch/draft/math-map.json \
  --equations ./work/smith2024/_scratch/draft/equations.json \
  --sections ./work/smith2024/_scratch/draft/split.json \
  --title "論文の邦題" --citation "Smith, A. (2024)..."
uv run python scripts/paper_translate_ja.py translate ./work/smith2024 --out ./output/smith2024

# 既存訳の再組版のみ（句読点を「、。」にする場合は --punctuation ja）
uv run python scripts/paper_translate_ja.py build ./work/smith2024 --out ./output/smith2024 --overwrite-edits
```

## リポジトリ構成

```text
paper-translate-ja/
├── README.md                  # 利用者向け案内（本ファイル）
├── docs/setup-for-ai.md       # AI エージェント向け自動セットアップ手順書
├── skill/                     # Claude Code / Codex / Cursor 用スキル本体
├── scripts/                   # 抽出・翻訳・検証・LuaLaTeX・Markdown 単一 CLI 群
├── setup/                     # Windows (setup.bat / setup.ps1)・macOS/Linux (setup.sh) 導入スクリプト
├── tests/                     # クロスプラットフォーム動作確認テスト
└── pyproject.toml             # Python 依存定義（uv）
```

## ライセンス

MIT License
