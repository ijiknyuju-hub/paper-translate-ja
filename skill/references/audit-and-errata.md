# 訳文監査・信頼度ラベルと原典 errata の扱い

機械検査（`verify --strict`）と LuaLaTeX コンパイル成功は構文・個数・数値・用語集一致だけを保証し、否定・増減・必要十分条件の意味逆転は検出しない。意味精度の保証には `audit` を通す。

配布や研究引用の前に、生成された `paper.ja.pdf` 内を `(?)`（未解決参照）と `\`（生の LaTeX 命令漏れ）で検索し、見つかれば取り込みまたはマクロ展開の不具合として直す。

## 1. 工程別モデル設定と信頼度ラベル（`reader_trust`）

初回セットアップ時に `~/.config/paper-ja/settings.json`（Windows は `%APPDATA%\paper-ja\settings.json` も可）で契約環境に合わせた実モデル ID を固定しておくと、未ログインやプラン対象外モデルへの暗黙フォールバックを防げる（秘密鍵は書かない）。

```json
{
  "default_audit_mode": "cross",
  "models": {
    "auto_fill": {"llm": "claude", "model": "claude-sonnet-5-6"},
    "audit_math": {"llm": "claude", "model": "claude-opus-5-6"},
    "auto_glossary": {"llm": "claude", "model": "claude-sonnet-5-6"},
    "audit_primary": {"llm": "claude", "model": "claude-opus-5-6"},
    "audit_verifier": {"llm": "gemini", "model": "gemini-4-neon-high"}
  }
}
```

各工程の値には、優先順の候補リストと推論強度 `effort`（`low`・`medium`・`high`・`xhigh`・`max`）も書ける。文字列なら `"<llm>:<model>@<effort>"`、`auto_fill` と `audit_math` では `"<model>@<effort>"` と書く。

```json
{
  "allow_payg_api": false,
  "models": {
    "audit_math": ["claude-opus-5-6@high", "claude-sonnet-5-6"],
    "audit_primary": [
      {"llm": "claude", "model": "claude-opus-5-6", "effort": "high"},
      {"llm": "codex", "model": "gpt-6.1-sol"}
    ],
    "audit_verifier": [
      {"llm": "gemini", "model": "gemini-4-neon-high"},
      {"llm": "claude", "model": "claude-opus-5-6", "effort": "high"}
    ]
  }
}
```

- **次の候補へ移る条件**：最初の呼び出しが、枠切れ・過負荷・残高不足・未ログインで断られたときだけ移り、stderr に `trying next candidate` と出す。応答の形式不正やタイムアウト、CLI の未導入、処理の途中で枠が切れた場合は移らない。
- **品質の下限**：`audit-math`、`cross` 監査、`--emit-verify` は軽量モデルの候補を飛ばす。`cross` の検証役は、実際に選ばれた1次監査モデルと別会社の候補だけを試す。適格な候補がすべて使えなければ終了コード 1 で止まる。
- **CLI 引数との関係**：`--model` を渡すとそのモデルに固定し、候補へは移らない。`--llm` だけなら、その LLM の候補に絞る。`--effort`・`--verifier-effort` は設定の `effort` より優先する。
- **`effort` が効く範囲**：`claude`・`codex`・`agy` に渡す。`gemini` CLI と API 直接呼び出し（`anthropic`・`openai`）では無視する。モデル名が `-high` のように同じ強度で終わる `agy` のモデルには重ねて渡さない。
- **従量課金 API**：`ANTHROPIC_API_KEY`・`OPENAI_API_KEY` があっても、既定では自動選択に使わず、`claude`・`codex` CLI 実行時にも子プロセス環境から外して定額サブスク枠を守る（検出キーは `doctor` に表示）。従量課金 API キーを使うには `"allow_payg_api": true` か環境変数 `PAPER_JA_ALLOW_PAYG_API=1` を設定するか、`--llm anthropic` 等を明示する。
- **外部へ委譲した結果の採点**：`--apply-primary`・`--apply-verify` では候補リストの先頭を既定の実施者とみなすため、実際に読ませたモデルを `--llm`・`--model`（検証は `--verifier-llm`・`--verifier-model`）で必ず渡す。

工程ごとの要件（画像入力の要否、軽量モデルの可否、パックでの委譲の可否、別会社の条件）は [stage-requirements.json](stage-requirements.json) にあり、外部のオーケストレータが担当モデルを選ぶときに読める。

`paper_ja.py` は訳文監査の状態（`prose_trust`）と数式照合の状態（`math_trust`）を分けて判定し、全体の `reader_trust` を決定する。軽量ティア（`luna`、`haiku`、`flash`、`lite`、`mini`、`nano`、`helium`、`small`）は世代を問わず `audit-math`・`cross` 監査・`high` スタンプの対象外となる。

```bash
# 環境に応じた自動選択（2社ログイン済みなら cross、1社のみなら single）
$PY "$S/paper_ja.py" audit "$P" --stamp

# 上位モデルと異社検証を明示して high 昇格を狙う場合
$PY "$S/paper_ja.py" audit "$P" --mode cross --llm claude --model claude-opus-5-6 \
  --verifier-llm gemini --shards 4 --max-repair-rounds 1 --stamp

# 1社契約メンバー（例：Claude Pro のみ）で明示実行する場合
$PY "$S/paper_ja.py" audit "$P" --mode single --shards 4 --max-repair-rounds 1 --stamp

# T3 Code 等で検証パスをサブエージェント（delegate_task 等）へ非同期委譲する場合
$PY "$S/paper_ja.py" audit "$P" --emit-verify
# -> 出力された $P/_scratch/audit-pack/verify_payload.txt だけを別会社の非軽量モデルに読ませて JSON 応答を保存
$PY "$S/paper_ja.py" audit "$P" --apply-verify "$P/_scratch/audit-pack/verify_reply.json" \
  --verifier-llm gemini --verifier-model gemini-4-neon-high --stamp

# T3 Code 等で1次監査や数式画像照合もサブエージェントへ委譲する場合（単体 CLI が枠外・未ログインのとき）
# 盲検性を保つため、各 batch_*.json / shard_*.txt は必ず1ファイルにつき独立した別セッション1つへ委譲する
$PY "$S/paper_ja.py" audit-math "$P" --model claude-opus-5-5 --emit-pack [--reuse-cache-model claude-opus-5-6]
# -> $P/_scratch/math-audit/pack/batch_*.json と tiles/*.png をバッチごとに別セッションで読ませて reply_*.json を保存
$PY "$S/paper_ja.py" audit-math "$P" --model claude-opus-5-5 --apply-pack "$P/_scratch/math-audit/pack"
# -> 終了コード 10（needs_next_round: true）のときは再読・記号再確認・確認読み用の新しい batch_*.json が出力されるため、
#    同様に reply_*.json を保存して終了コード 0（合格）または 1（失敗）になるまで --apply-pack を繰り返す
#    途中のラウンドで止めると、以前の合格スタンプは無効のままになる。終了コード 1 のパックは再提出できないので、
#    式を直して --emit-pack からやり直す（合格済みの式はキャッシュされ、読み直しは残りだけ）

$PY "$S/paper_ja.py" audit "$P" --emit-primary --shards 2
# -> $P/_scratch/audit-pack/primary/shard_*.txt をシャードごとに別セッションで読ませて reply_*.json を保存
$PY "$S/paper_ja.py" audit "$P" --apply-primary "$P/_scratch/audit-pack/primary" \
  --llm claude --model claude-opus-5-5 --emit-verify
# -> 不合格のパックは再提出できない。--emit-primary からやり直す。修正済みで異社検証が済んでいない段落は、
#    次に --emit-primary / --emit-verify / --mode cross のどれを使っても検証対象へ自動で引き継がれる
```

| 経路 | 訳文監査（`prose_trust`） | 数式照合（`math_trust`） | 最終 `reader_trust` |
|---|---|---|---|
| PDF | 異社クロス検証合格（`verified`） | `audit-math` 合格（`verified`） | `high` |
| TeX | 異社クロス検証合格（`verified`） | TeX 直取り込み・未変換トークン 0（`tex_direct` / `verified`） | `high` |
| PDF / TeX | 1社独立検証合格（`ai_checked`） | 合格または未実施 | `ai_checked` |
| PDF | 未実施（`audit.json` なし） | `audit-math` 合格（`verified`） | `ai_checked` |
| PDF / TeX | スタンプ後に訳文・式・表・図を編集（`stale`） | 任意 | `machine_checked` |
| PDF / TeX | 未実施 | 未実施 | `machine_checked` |

処理の仕組み：

1. 段落と表行に秘匿連番 ID を振り、検出力確認用の人工誤訳（カナリア）を混入する。
2. 1次監査モデルが並列（既定 `--shards 4`）で英日を照合し、`critical` / `major` の最小置換パッチを適用する（`minor` も適用するときは `--apply-minor`）。
3. 検証パスを実行する（検証側にも盲検カナリアを混入し、ゴム印応答を排除する）：
   - `cross`：1次とは別会社の非軽量モデルが、適用差分と長文 `ok` 段落の 10% 抜き取り＋検証カナリアを検査する。
   - `single`：同一会社の別セッション（文脈を持たない独立呼び出し）が同じ差分＋抜き取り＋検証カナリアを検査する（1社契約時の既定モデルは枠消費を抑える `claude-sonnet-5-6`）。`write_stamp` 内でベンダ一致を検査するため、同一会社では `high` は付与されず必ず `ai_checked` になる。
4. 検証カナリア検出率 100% のうえで残存指摘が出た項目だけを1回自動修復し（`--max-repair-rounds 1`、誤指摘の場合は原文を壊さず未解決として残す）、未解決0・欠落0・1次/検証カナリア検出率 100%・機械エラー0・検証残存0・`verify --strict` 合格のときだけ `meta/audit.json` に実モデル ID つきのハッシュ束縛スタンプを書く。

スタンプ後に訳文・数式・表・図を1箇所でも変更すると `prose_trust: stale` となって `machine_checked` に戻るため、変更後は再度 `audit --stamp` と `build --overwrite-edits` を実行する。

## 2. `audit` や `audit-math` が通らないときの対処

- **別会社 CLI の未ログインエラー**：`doctor` を実行して `unauthenticated` 表示を確認する。該当 CLI にログインするか（`agy login` / `codex login` / `claude auth login`）、1社契約環境なら `--mode single` を使う。
- **`canary_recall < 1.0`（1次カナリア見逃し）**：1次モデルを上位モデル（`--model claude-opus-5-6` 等）に上げて再実行する。1次カナリア失敗時はパッチが本文へ書き込まれない。
- **`verifier_canary_recall < 1.0`（検証カナリア見逃し）**：1次パッチ適用後の検証モデルが盲検カナリアを見逃したため、修復とスタンプを停止している。検証モデルを非軽量の標準・上位モデル（`--verifier-model gemini-4-neon-high` 等）に上げて再実行する。
- **`unresolved`・`missing_ids`・検証残存が残る**：`$P/_scratch/audit-pack/audit_report_v2.json` の該当 ID（検証役の誤指摘で修復が見送られた箇所を含む）を原文と見比べ、必要なら `$P/ja/parts/<stem>.ja.txt` を手で直して `$PY "$S/paper_ja.py" adopt "$P" <stem> --reason "<理由>"` で登録し、再実行する。
- **`claude` 未契約環境での PDF 数式照合**：`audit-math` の画像照合は `claude` CLI を使用する。Gemini や Codex 単体契約で PDF 経路を使う場合は、原典 PDF ページ画像（200〜300dpi）と `rebuild/equations.json`・`rebuild/inline-math.json`（上下添字、`\bar` と `\tilde`、分母の範囲、不等号の向き）を目視または契約中のエージェントで照合する。

## 3. 原論文の誤植・内部不整合（errata）

原論文自体の誤植を翻訳ミスと混ぜたり、黙って式を書き換えたりしない。`$P/rebuild/STATUS.md`（なければ作成）の `## 原論文 errata` に記録し、次の A / B / C から選ぶ。

- **A. 原文どおり転記**：疑義はあるが著者の意図が一意に確定できないとき（`audit-math` が `source_erratum_suspects` に分離したものを含む）。式は原典どおり残し、STATUS に疑義を記録する。
- **B. 補正＋注記**：前後の定義・導出から誤植と本来の式が一意に確定できるときだけ、補正後の式を載せ、本文直後に1文の訳注と STATUS に原文・根拠を残す。
- **C. 両方併記＋注記**：本文中で数値や記号が食い違うとき、双方を残して整合する側を注記する。
