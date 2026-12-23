対象読者: 人間

# paper-translate-ja

英語の数理・交通・OR・理工系論文（PDF または arXiv TeX ソース）を省略なく日本語へ全訳し、日本語学術組版 PDF（LuaLaTeX・`jlreq`・原ノ味フォント）と Obsidian 互換 Markdown ノートを自動生成するツールと AI エージェント向けスキルです。Windows 11・macOS・Linux に対応しています。

## いちばん簡単な始め方

お使いの AI エージェント（Claude Code、Antigravity、Codex、Cursor など）に、このリポジトリの URL を渡して次のように伝えてください。

```text
https://github.com/ijiknyuju-hub/paper-translate-ja を読んで、私の PC に paper-ja スキルをセットアップしてください。
不足しているものがあれば案内しながら進めてください。
```

AI エージェント向けの詳細手順は [docs/setup-for-ai.md](docs/setup-for-ai.md) にまとめてあります。

## 主な特徴

- 全文翻訳と数式保持
  - 要約や抄訳ではなく、要旨・命題・証明・表・付録まで全文を翻訳し、インライン数式と番号付き数式をプレースホルダで保護します。
- 原典画像による数式自動照合（`audit-math`）
  - PDF 経路では原典ページ画像（220dpi）と抽出数式を突き合わせ、添字・アクセント記号・分数の転記ミスを自動補正して LuaLaTeX 構文検査まで通します。1社契約環境では既定で `claude-sonnet-5-6`（2社以上環境や `--model claude-opus-5-6` 明示時は Opus）を使います。
  - TeX 経路では `.tex` ソースから直接取り込み、原典 PDF がある場合は式番号を突合します。
- 機械検査と意味監査（`verify`・`audit`）
  - 段落数・数式プレースホルダ・表の数式・年号・要約防止の文字数比率を機械検査します。`build` は `verify` エラーがある場合に停止します（強制出力する場合は `--allow-verify-errors` を渡します）。
  - 意味逆転や抜け漏れを防ぐため、人工誤訳カナリアを含む訳文監査を実行します。2社以上の CLI にログインしていれば異社クロス検証（信頼度 `high`）、Claude Pro など1社契約の環境でも枠を抑えた Sonnet 中心の単一プロバイダ2パス検証（信頼度 `ai_checked`）が自動で選ばれます。
- PLaMo 3 Translate 対応（API・ローカル両対応）
  - 推奨の公式 API（`--backend api --jobs 4`）は GPU なしノート PC でも数分で全訳できます。`2027-01-31` までは無料試用枠 `plamo-3.0-translate-trial` が利用でき、終了後はデータ非保持の有料プランで `PLAMO_API_MODEL=plamo-3.0-translate` へ切り替えられます。
  - 査読中の未公開原稿など外部サーバーへ送信できない論文は、手元の GGUF モデルを使う `--backend local` でオフライン翻訳できます。
- 学術組版 PDF と Obsidian ノート同時出力
  - `jlreq`・原ノ味フォント・`unicode-math`・全角句読点「，．」既定（`--punctuation ja` で「、。」へ切替可）で組版し、ノート冒頭および PDF 末尾の略語・英語表記一覧、折りたたみ記号表つきの `paper.ja.md`、再ビルドで上書きされない `notes.md` を出力します。

## 手動セットアップ

### Windows

Git が入っていない環境でも ZIP から導入できます。

1. GitHub ページ右上の緑色 `Code` ボタン → `Download ZIP` をクリックして保存します。
2. 保存した ZIP ファイルを右クリック →「すべて展開」で任意のフォルダへ展開します。
3. 展開したフォルダ内で `setup\setup.bat` をダブルクリックするか、フォルダ内で右クリック →「ターミナルで開く」を選び、次を実行します。

ユーザー名に空白や日本語などの非 ASCII 文字が含まれる環境では TinyTeX が自動で `C:\ProgramData\TinyTeX` 等に配置されます。

```powershell
powershell -ExecutionPolicy Bypass -File .\setup\setup.ps1
```

Codex や Antigravity でも使う場合は `-SkillTarget both` を付けてください。

### macOS / Linux

```bash
git clone https://github.com/ijiknyuju-hub/paper-translate-ja.git
cd paper-translate-ja
bash setup/setup.sh
```

Codex や Antigravity でも使う場合は `bash setup/setup.sh --both` を実行してください。

### PLaMo API キーの登録

チャット画面や設定ファイルにキーを直接貼り付けず、OS の安全な領域に登録します。

- macOS：`security add-generic-password -a "$USER" -s PLAMO_API_KEY -w`
- Windows：スタートメニューから「環境変数」を開き、ユーザー環境変数に `PLAMO_API_KEY` を追加

登録後、次を実行してすべて `[OK]` になれば準備完了です。

```bash
uv run python scripts/paper_ja.py doctor --compile-check
```

## 使い方

セットアップ後、AI エージェントに原典 PDF または arXiv の `.tex` パスを渡して次のように頼むだけです。

```text
この論文 /path/to/paper.pdf を paper-ja スキルで日本語に全訳してください。
```

CLI を直接実行する例：

```bash
# TeX ソースからの取り込み
uv run python scripts/paper_ja.py ingest-tex ./src/main.tex ./work/smith2024

# PDF からの抽出・適用（未解決数式は auto-fill で自動下書き充填可能）
uv run python scripts/paper_ja.py extract paper.pdf ./work/smith2024/_scratch/draft
uv run python scripts/paper_ja.py auto-fill ./work/smith2024/_scratch/draft
uv run python scripts/paper_ja.py apply ./work/smith2024/_scratch/draft ./work/smith2024 \
  --map ./work/smith2024/_scratch/draft/math-map.json \
  --equations ./work/smith2024/_scratch/draft/equations.json \
  --sections ./work/smith2024/_scratch/draft/split.json \
  --title "論文の邦題" --citation "Smith, A. (2024)..."

# 数式照合 → PLaMo 翻訳・組版 → 訳文監査 → 最終ビルド
uv run python scripts/paper_ja.py audit-math ./work/smith2024
uv run python scripts/paper_ja.py translate ./work/smith2024 --backend api --jobs 4 --auto-glossary --out ./output/smith2024
uv run python scripts/paper_ja.py audit ./work/smith2024 --stamp
uv run python scripts/paper_ja.py build ./work/smith2024 --out ./output/smith2024 --overwrite-edits
```

Obsidian へ同期したい場合は `--out` の代わりに環境変数 `PAPER_JA_VAULT_DIR` を設定するか、`--vault-dir <Vault/papers>` を渡してください。

## テストの実行

```bash
uv run python -B -m unittest discover -s tests -p "test_*.py"
```

## リポジトリ構成

```text
paper-translate-ja/
├── README.md                  # 利用者向け案内
├── docs/setup-for-ai.md       # AI エージェント向け自動セットアップ手順書
├── skill/                     # AI エージェント向けスキル本体（paper-ja）
├── scripts/                   # 抽出・数式照合・翻訳・検証・監査・組版 CLI 群
├── setup/                     # OS 別セットアップスクリプトとスキル同期ツール
├── tests/                     # 単体・回帰テスト群
└── pyproject.toml             # Python 依存定義（uv）
```

## 更新とアンインストール

### スキルの更新

スキルはインストール先へコピーして配置されるため、リポジトリ更新（`git pull` または新しい ZIP の展開）後に次を実行して反映します。

```bash
uv run python setup/install_skill.py --clean
# Codex / Antigravity も使う場合
uv run python setup/install_skill.py --target both --clean
```

### アンインストール

不要になった場合は、以下を削除します。

- インストール先スキルフォルダ：`~/.claude/skills/paper-ja`、`~/.agents/skills/paper-ja`
- TinyTeX フォルダ：Windows は `%APPDATA%\TinyTeX`（退避時は `C:\ProgramData\TinyTeX`、`%LOCALAPPDATA%\TinyTeX`、または `C:\TinyTeX`）、macOS は `~/Library/TinyTeX`、Linux は `~/.TinyTeX`（必要ならユーザー環境変数 `PATH` の TinyTeX 項目も削除）
- `uv` キャッシュ：`uv cache clean`（または `%LOCALAPPDATA%\uv\cache` / `~/.cache/uv`）
- 本リポジトリのフォルダ

## 注意事項

査読中の未公開原稿など外部サーバーへ送信してはいけない原稿には、PLaMo API や外部送信を行うコマンドを使わず、オフラインの `--backend local` のみを使用してください。`--backend local` を指定していても、次のコマンド・オプションは外部へデータを送信するため、完全ローカル処理にする場合は付けないでください。

- `--auto-glossary`：論文抜粋を外部 LLM CLI へ送信
- `auto-fill` / `audit-math`：原典ページ画像を外部 LLM CLI へ送信
- `audit`：原文と訳文を外部 LLM CLI へ送信
- `check-arxiv`（および `extract --check-arxiv`）：表題等を arXiv API へ照会

## ライセンス

本リポジトリのコード・スキルは MIT License です。なお PDF 抽出で使用する実行時依存ライブラリ PyMuPDF は AGPL-3.0（または商用ライセンス）で提供されています。
