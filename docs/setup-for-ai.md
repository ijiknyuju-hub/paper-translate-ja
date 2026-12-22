# AI エージェント向けセットアップ手順書（対象読者: AI）

この文書は，利用者から「`paper-translate-ja` をセットアップして」と頼まれた AI エージェント（Claude Code・Codex・Cursor 等）が，利用者の PC 環境（Windows / macOS / Linux）を診断しながら対話で導入を完了させるための手順書です．

## 完了条件

次のすべてが満たされたらセットアップ完了です．

1. `uv run python scripts/paper_translate_ja.py doctor --smoke-pdf` が `ok: true` かつ `smoke_pdf.ok: true`（`missing_chars: 0`）を返すこと．
2. スキルが利用者の環境（Claude Code なら `~/.claude/skills/paper-translate-ja/SKILL.md`）へ配置されていること．
3. 利用者が選んだ翻訳バックエンド（ローカル PLaMo 8B/2B，PLaMo 公式 API，または Claude 直接翻訳）がすぐ使える状態になっていること．

## 手順

### Step 1. リポジトリの取得と基礎環境の自動導入

1. まだローカルにリポジトリがなければ，利用者が希望する場所（既定は `~/paper-translate-ja` または `%USERPROFILE%\paper-translate-ja`）へ `git clone https://github.com/ijiknyuju-hub/paper-translate-ja.git` を実行する．
2. リポジトリのルートで，OS に応じたセットアップスクリプトを実行する．
   - **Windows**：`powershell -ExecutionPolicy Bypass -File .\setup\setup.ps1`（または `setup\setup.bat`）
   - **macOS / Linux**：`bash setup/setup.sh`
3. このスクリプトは以下を自動で導入する．
   - `uv` と Python 3.11 仮想環境（`pymupdf`・`pillow`・`pylatexenc`）
   - TinyTeX と日本語学術組版パッケージ（`luatexja`・`jlreq`・`haranoaji`・`unicode-math`・`tex-gyre`・`booktabs`・`tabularx`・`adjustbox` 等）
   - `~/.claude/skills/paper-translate-ja/` へのスキル本体と `scripts/` の配置（Codex 等の別クライアントを使う場合は同じフォルダを `~/.agents/skills/paper-translate-ja/` へコピーする）

### Step 2. 環境診断の実行

```bash
uv run python scripts/paper_translate_ja.py doctor --smoke-pdf
```

返された JSON から以下を読み取る：
- `os`, `ram_gb`, `gpu`
- `ok`, `lualatex`, `tex_packages`, `smoke_pdf`
- `plamo`（`llama_server`, `gguf_8b`, `gguf_2b`, `api_key_set`, `recommended_mode`）

`smoke_pdf.ok` が `false` の場合は，`tex_packages` で `false` になっているパッケージを `tlmgr install` で補い，再度 `doctor --smoke-pdf` を通す．

### Step 3. 利用者への短い確認（1回にまとめる）

診断結果（OS・RAM・GPU・日本語 PDF 組版 OK かどうか）を簡潔に伝えたうえで，次の2点を利用者に確認する．

1. **翻訳エンジンの選び方**（PC の `ram_gb` と `gpu` に合わせておすすめを1つ先頭に示す）：
   - **ローカル PLaMo 3 Translate 8B**（RAM 12GB 以上推奨・完全無料・オフライン可・約 5GB のモデル取得が必要）
   - **ローカル PLaMo 3 Translate 2B**（RAM 8GB 前後向け・完全無料・約 1.5GB で軽量）
   - **PLaMo 3 Translate 公式 API**（PC の性能を問わず数十秒で完了・`PLAMO_API_KEY` の発行が必要）
   - **Claude / AI 直接翻訳**（追加ソフトも API キーも不要・今使っている AI の枠だけで完結）
2. **普段の作業フォルダと Obsidian 連携の有無**：
   - 任意の作業フォルダ（毎回指定することも可）
   - Obsidian を使っている場合のみ，Vault 内の `papers/` パス（環境変数 `PAPER_TRANSLATE_OBSIDIAN_VAULT` に設定すると自動同期される）

### Step 4. 選ばれた翻訳エンジンの導入を誘導する

#### A. ローカル PLaMo（8B または 2B）を選んだ場合

次のいずれか簡単な方を利用者の環境に合わせて案内・実行する．

- **方法 1（LM Studio を使う・GUI で簡単）**：
  1. 利用者に [LM Studio](https://lmstudio.ai/) をインストールしてもらう．
  2. LM Studio のモデル検索から `pfnet/plamo-3-translate-8b-gguf`（軽量版は `2b`）の Q4_K_M をダウンロードしてもらう．
  3. ダウンロードが終われば LM Studio を起動したままにする必要はなく，`paper_translate_ja.py translate` が同梱の `llama-server` と GGUF を自動で検出・起動・終了する．
- **方法 2（CLI のみ・LM Studio 不要）**：
  - `llama-server`（Windows は `winget install ggml.llamacpp` または GitHub Releases の `llama.cpp` バイナリ，macOS は `brew install llama.cpp`）を導入する．
  - Hugging Face から `pfnet/plamo-3-translate-8b-gguf`（または `2b`）の Q4_K_M `.gguf` を `~/.cache/paper-translate-ja/models/`（Windows は `%USERPROFILE%\.cache\paper-translate-ja\models\`）へ保存する．
  - 保存後，`doctor` を再実行して `plamo.llama_server` と `plamo.gguf_8b`（または `gguf_2b`）が検出されることを確認する．

#### B. PLaMo 公式 API を選んだ場合

- 利用者に Preferred Networks のプラットフォームで `PLAMO_API_KEY` を発行してもらう．
- 環境変数へ設定する（API キー自体は会話ログやリポジトリに残さない）：
  - Windows PowerShell: `[Environment]::SetEnvironmentVariable("PLAMO_API_KEY", "<KEY>", "User")`
  - macOS / Linux: `~/.zshrc` 等へ `export PLAMO_API_KEY="<KEY>"` を追記（または利用者に設定してもらう）

#### C. Claude / AI 直接翻訳を選んだ場合

- 追加導入は不要．スキル手順の「翻訳方法 B（AI 直接翻訳 → `adopt` → `verify --strict` → `build`）」でそのまま動かせることを案内する．

### Step 5. 最終確認と最初の使い方案内

1. `uv run python scripts/paper_translate_ja.py doctor --smoke-pdf` を再実行し，`ok: true` と選択した翻訳モードの準備完了を確認する．
2. 利用者へ，次に論文を訳すときの1行指示例を伝えて完了とする．
   - 例：`この PDF を paper-translate-ja スキルで全訳して，作業フォルダは ./work/smith2024 にしてください`
