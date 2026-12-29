対象読者: AI

# AI エージェント向けセットアップ手順書

この文書は、利用者から「`paper-translate-ja` をセットアップして」と頼まれた AI エージェント（Claude Code、Antigravity、Codex、Cursor 等）が、利用者の PC 環境（Windows / macOS / Linux）を診断しながら導入を完了させるための手順書です。

## 完了条件

次のすべてが満たされたらセットアップ完了です。

1. インストール先スキルに対して `uv run --script "$S/paper_ja.py" doctor --compile-check`（`$S` はインストール先スキルの `scripts` フォルダ、`uv` がない環境のみ `$PY "$S/paper_ja.py"`）が終了コード 0 を返し、Python・TeX・Compile が `[OK]` であること。
2. スキルが利用者のエージェント置き場（Claude Code は `~/.claude/skills/paper-ja/SKILL.md`、Codex / Cursor / Antigravity は `~/.agents/skills/paper-ja/SKILL.md`）へ配置されていること。
3. 利用者が選んだ翻訳バックエンド（PLaMo 公式 API またはローカル PLaMo 8B）が `[OK]` になっていること。

## 手順

### Step 1. リポジトリ取得と基礎環境の導入

1. ローカルにリポジトリがなければ、利用者が希望する場所（既定は `~/paper-translate-ja` または `%USERPROFILE%\paper-translate-ja`）へ `git clone https://github.com/ijiknyuju-hub/paper-translate-ja.git` を実行する。
2. リポジトリ直下で OS に応じた導入スクリプトを実行する。
   - Windows：`powershell -ExecutionPolicy Bypass -File .\setup\setup.ps1`（Codex / Antigravity も使う場合は `-SkillTarget both`）
   - macOS / Linux：`bash setup/setup.sh`（Codex / Antigravity も使う場合は `--both`）
3. このスクリプトは次を自動導入する。
   - `uv` と Python 3.11 仮想環境（`pymupdf`、`pillow`）
   - TinyTeX と日本語学術組版パッケージ一式（Windows でユーザー名に空白や日本語などの非 ASCII 文字がある場合は自動で `C:\ProgramData\TinyTeX` 等に配置）
   - `setup/install_skill.py` による `paper-ja` スキルと `scripts/` の配置

### Step 2. 環境診断

`$S` をインストール先スキルの `scripts` フォルダ（例：`~/.claude/skills/paper-ja/scripts` または `~/.agents/skills/paper-ja/scripts`）として次を実行する（`uv` がない環境のみ `$PY "$S/paper_ja.py"`）。

```bash
uv run --script "$S/paper_ja.py" doctor --json --compile-check
```

JSON から次を確認する。
- `python.ok`（Python 3.11 以上、`pymupdf`、`pillow`）
- `tex.ok` と `tex.fix`（不足パッケージがあれば `tlmgr install ...` を実行する）
- `compile_check.ok`（日本語＋数式＋`\digamma` の初回フォントキャッシュ構築と組版成功）
- `translation.api_key_set`、`translation.local_ok`
- `audit.default_mode`（2社ログイン済みなら `cross`、1社のみなら `single`、`unauthenticated` があればログインコマンドを案内）
- `models.stages` と `models.warnings`（工程ごとのモデル・推論強度・予備の候補数と、使える候補がない工程の警告）

### Step 3. 利用者への短い確認（1回にまとめる）

診断結果を簡潔に伝えたうえで、未設定の項目だけを確認する。

1. 翻訳バックエンドの選択
   - PLaMo 公式 API（推奨・PC 性能を問わず高速。`2027-01-31` まで無料試用枠 `plamo-3.0-translate-trial` が利用可能、終了後はデータ非保持の有料プランで `PLAMO_API_MODEL=plamo-3.0-translate`）
   - ローカル PLaMo 3 Translate 8B（オフラインや査読中など機密原稿向け。RAM 12GB 以上推奨、LM Studio 等で `pfnet/plamo-3-translate-8b-gguf` を取得）
2. 出力先
   - Obsidian Vault を使う場合は `PAPER_JA_VAULT_DIR` に Vault 内の `papers` フォルダ絶対パスを設定（未設定時は `Documents/Obsidian Vault/papers` を自動探索）
   - Obsidian を使わない場合は、翻訳時に `--out <出力先>` を指定すればよい
3. 工程別モデルの固定（`~/.config/paper-ja/settings.json`、Windows は `%APPDATA%\paper-ja\settings.json` も可）
   - 利用者が契約・ログイン済みの CLI（`claude`、`agy`/`gemini`、`codex` 等）を確認し、軽量ティア（`luna`、`haiku`、`flash`、`lite`、`mini`、`nano`、`helium`、`small`）を除いた実モデル ID を `models`（`auto_fill`、`audit_math`、`auto_glossary`、`audit_primary`、`audit_verifier`）に設定する（1社契約のみなら `default_audit_mode: "single"` と `claude-sonnet-5-6` を設定）。枠切れや未ログインに備えて優先順の候補リストを、必要なら推論強度 `effort` も書ける（書式は [skill/references/audit-and-errata.md](../skill/references/audit-and-errata.md)）。API キー等の秘密情報は `settings.json` に書かない。
   - `ANTHROPIC_API_KEY`・`OPENAI_API_KEY` は従量課金になるため、既定では自動選択に使わない。`doctor --json` の `audit.payg_skipped` に名前が出たら利用者に伝え、使うと答えた場合だけ `"allow_payg_api": true` を設定する。

### Step 4. API キーの安全な登録（API 利用時）

API キーの値自体はチャット履歴・コマンド引数・リポジトリ内ファイルへ絶対に書かない。

- macOS：`security add-generic-password -a "$USER" -s PLAMO_API_KEY -w` を利用者自身のターミナルで実行してもらい、入力欄へ貼り付けてもらう。
- Windows：スタートメニューから「環境変数」を開き、ユーザー環境変数に変数名 `PLAMO_API_KEY` を登録してもらう。
- Linux：所有者のみ読み取り可能なファイル経由で環境変数 `PLAMO_API_KEY` を読み込む。

### Step 5. 最終確認

```bash
uv run --script "$S/paper_ja.py" doctor --compile-check
```

終了コード 0 を確認したら、開いている Claude Code やターミナルがある場合は PATH 反映のため一度再起動するよう案内し、論文翻訳の頼み方（原典 PDF または `.tex` のパスを渡して「`paper-ja` で全訳して」と伝えるだけ）を伝えて完了とする。

## 更新とアンインストール

- **更新**：リポジトリを更新（`git pull` または ZIP 再展開）したあと、リポジトリ直下で `uv run python setup/install_skill.py --clean`（両方使う場合は `--target both --clean`）を実行してインストール先スキルを同期する。
- **アンインストール**：インストール先スキルフォルダ（`~/.claude/skills/paper-ja`、`~/.agents/skills/paper-ja`）、TinyTeX フォルダ（Windows: `%APPDATA%\TinyTeX` / `C:\ProgramData\TinyTeX` / `%LOCALAPPDATA%\TinyTeX` / `C:\TinyTeX`、macOS: `~/Library/TinyTeX`、Linux: `~/.TinyTeX`）、`uv` キャッシュ（`uv cache clean` または `%LOCALAPPDATA%\uv\cache` / `~/.cache/uv`）およびリポジトリ本体を削除する。
