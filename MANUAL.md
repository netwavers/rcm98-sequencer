# RCM98-style TUI MIDI Sequencer 操作マニュアル

カモンミュージック「レコンポーザ/98（RCM-PC98）」の操作感を踏襲した、Linux ターミナル（80×25 対応・キーボード操作完結）向け MIDI シーケンサーの操作マニュアルです。

---

## 1. 起動方法

プロジェクトルート（`rcm98-sequencer/`）で実行します。

### 起動スクリプト（おすすめ）
リポジトリ直下のシェルスクリプトを使うと、どのディレクトリからでも（シンボリックリンク経由でも）簡単に起動できます。

```bash
# 新規の空ソングで起動（agy が入っていれば AI バックエンドも自動有効化）
./rcm98.sh

# 既存ファイルを開いて起動
./rcm98.sh path/to/song.rcp

# MCP ライブ連携（IPC）付きで起動
./rcm98.sh path/to/song.rcp --ipc

# AI 自動連携を無効化して起動
./rcm98.sh --no-ai path/to/song.rcp
```

### 基本起動（直接 Python 実行）
```bash
# 新規の空ソングで起動
.venv/bin/python main.py
# または
.venv/bin/python main.py --new

# 既存ファイルを開いて起動（.rcp / .r36 / .g36 / .mid / .midi）
.venv/bin/python main.py path/to/song.rcp
```

### AI アシスト付きで起動（Antigravity CLI `agy` 駆動・推奨）
API キー不要で、ローカルの `agy` CLI をバックエンドに使えます。
```bash
RCM98_AI_CMD=".venv/bin/python scripts/ai_agy.py" .venv/bin/python main.py path/to/song.rcp
```

### その他の AI バックエンドで起動
- **任意の CLI コマンド（stdin→stdout で JSON を返すコマンド）**:
  ```bash
  RCM98_AI_CMD="your-agent-command" .venv/bin/python main.py path/to/song.rcp
  ```
- **Gemini API（`google-genai`）**:
  ```bash
  GEMINI_API_KEY="YOUR_KEY" .venv/bin/python main.py path/to/song.rcp
  ```
  ※ `RCM98_AI_CMD` と `GEMINI_API_KEY` の両方がある場合は `RCM98_AI_CMD` が優先されます。

### 音源出力の自動選択
起動時は以下の優先順で出力先を開きます。
1. `fluidsynth` と SoundFont が見つかる場合: FluidSynth を自動起動（GM 音源扱い）
2. 既存の MIDI 出力ポートがある場合: そのポートに接続
3. どちらもない場合: `null` 出力（再生画面や編集はそのまま利用可能）

起動後にトラック画面の `F7` で出力ポートを切り替えられます。

---

## 2. 画面構成

アプリは大きく以下の画面・オーバーレイで構成されています。

- **トラック画面（メイン）**: トラック一覧（CH、PLAY/MUTE/SOLO、メモ、データ量など）と曲全体の管理。
- **編集画面**: 上部にグラフィック領域（ピアノロール / リズムマップ / コントローラレーン）、下部に数値イベントリスト（NOTE / ST / GT / VEL / 情報）。
- **ファイルマネージャ**: `L`（LOAD）/ `F6`（SAVE AS）で開くディレクトリブラウザ。
- **HELP オーバーレイ**: `?` で開くキーリファレンス（上下 / PgUp / PgDn でスクロール）。
- **AI プレビュー画面**: `Ctrl+E` の生成結果や読み込み JSON を確認・適用する画面。

最下行のステータスバーには操作結果や入力プロンプト、その下のヘルプ行には現在画面の主要キーが表示されます。

---

## 3. グローバル操作（全画面共通）

| キー | 機能 |
| --- | --- |
| `F1` | 曲頭から再生（PLAY） |
| `F2` | 現在位置から再生（POINT PLAY） |
| `F3` | 一時停止から再開（RESUME） |
| `F4` | 一時停止（PAUSE） |
| `F5` | 停止（STOP） |
| `Ctrl+L` | 区間ループ再生の小節範囲を設定（例: `1-4`、空で OFF） |
| `Ctrl+K` | メトロノームクリック ON/OFF |
| `G` | `GM-MAP` / `GS-MAP` 変換切替（NOTE フィールド以外で有効） |
| `U` | Undo（元に戻す） |
| `Ctrl+R` | Redo（やり直す） |
| `Ctrl+E` | AI アシストメニューを開く（生成中はキャンセル確認） |
| `?` | キーリファレンス（HELP）表示 / 閉じる |
| `Q` / `F10` | 終了（未保存変更がある場合は `y/N` 確認） |

> **NOTE**: 編集画面でカーソルが `NOTE` フィールドにあるとき、`A`–`G` は音名入力として優先されます。

---

## 4. トラック画面の操作

### ナビゲーション・再生
| キー | 機能 |
| --- | --- |
| `↑` / `↓` | トラック選択 |
| `Enter` | 選択トラックの編集画面を開く |
| `M` | 曲頭から再生（PLAY） |
| `P` | 先頭小節から再生（POINT PLAY） |
| `T` | 選択トラックの `MUTE` / `PLAY` 切替（再生中も即時反映） |
| `Space` | 選択トラックの `SOLO` ON/OFF 切替（再生中も即時反映） |

### トラック設定・音源調整
| キー | 機能 |
| --- | --- |
| `C` | MIDI チャンネル設定（`0`=OFF、`1`–`16`） |
| `K` | キートランスポーズ `KEY+`（`-63`〜`63`） |
| `S` | ステップずらし `ST+`（`-480`〜`480`） |
| `E` | トラックメモ編集（最大36文字） |
| `O` | チャンネルのプログラムチェンジ上書き（空 / `c` で解除） |
| `B` | ピッチベンドレンジ手動上書き（`1`–`24`、空 / `a` で `AUTO`） |

### トラック一括操作（`D`）
`D` を押すと以下のサブメニューが開きます。

| キー | 機能 |
| --- | --- |
| `y` | 現在トラックをクリップボードにコピー |
| `p` | コピー済みトラックを現在トラックへペースト |
| `c` | 現在トラックをクリア |
| `s` | 1つ下のトラックとスワップ |
| `S` | 1つ上のトラックとスワップ |
| `m` | コピー済みトラックを現在トラックにマージ |

### 曲設定 `CONF`（`H`）
| キー | 機能 |
| --- | --- |
| `1` | 曲タイトル（最大64文字） |
| `2` | テンポ（`20`–`300` BPM、小数対応 例: `117.5`） |
| `3` | 拍子（例: `4/4`, `3/4`, `6/8`） |
| `4` | 調号（例: `C`, `F#m`, `Bb`） |
| `5` | タイムベース（内部 TB480 固定） |
| `6` | PlayBias（`-63`〜`63`） |
| `7` | `AUTO-KEY`（Krumhansl-Schmuckler 法で調号を自動検出・設定） |

### ファイル・ポート・RCM テーブル
| キー | 機能 |
| --- | --- |
| `N` | 新規ソング作成（未保存確認あり） |
| `L` | ファイルマネージャを開いて `LOAD`（未保存確認あり） |
| `W` | クイック SMF 書き出し（`.mid`） |
| `F6` | ファイルマネージャを開いて `SAVE AS`（既定 `.g36`、拡張子 `.g36`/`.mid`/`.rcp`/`.r36` で自動判別） |
| `F7` | MIDI 出力ポート切替（`0` で `null`、`1`〜 で検出ポート、`s` でシンセプラグイン選択） |
| `F8` | RCM 固有テーブル編集 |
| `F9` | シンセプラグイン／プリセット選択（`FluidR3 GM`, `GeneralUser GS`, `TimGM6mb`, 外部プラグイン） |

`F8`（RCM TABLES）の書式:
- `1`: リズムアサイン（`1`–`32`）— `idx,name,note,gate`（例: `1,Kick,36,1`）
- `2`: ユーザー SysEx（`0`–`7`）— `idx,memo|hex`（例: `0,Rst|7E 7F 09 01 F7`）

---

## 5. ファイルマネージャ（LOAD / SAVE AS）

トラック画面で `L`（読み込み）または `F6`（名前を付けて保存）を押すと開きます。

### 共通操作
| キー | 機能 |
| --- | --- |
| `↑` / `↓` | 項目選択 |
| `PgUp` / `PgDn` / `Home` / `End` | ページ移動 / 先頭・末尾へ |
| `Backspace` | 親ディレクトリへ移動 |
| `F` | フィルタ切替（`MIDI/RCP` ⇄ `ALL FILES`） |
| `H` | ホームディレクトリ（`~`）へ移動 |
| `Esc` | キャンセル |

### LOAD モード（`L`）
- `Enter`: フォルダなら開く、ファイル（`.rcp` / `.r36` / `.g36` / `.mid` / `.midi`）なら読み込み。

### SAVE AS モード（`F6`）
- `Tab`: ファイル一覧 ⇄ ファイル名入力欄のフォーカス切替（`E` でも入力欄へ移動可能）。
- 一覧フォーカスで `Enter`: フォルダなら開く、ファイルならその名前を入力欄へコピー。
- ファイル名入力欄で `Enter`: 保存を実行。拡張子によって形式を自動選択します。
  - `.g36`: G36 形式（6バイトイベント、**既定・推奨**。TB480 そのまま無劣化保存）
  - `.rcp` / `.r36`: レガシー RCP 形式（TB48 / 4バイトイベント。非10倍数 tick がある場合は劣化警告付き）
  - `.wav` / `.mp3` / `.flac` / `.ogg`: FluidSynth（＋`ffmpeg`）で再生忠実なオーディオをバックグラウンド書き出し（MUTE/SOLO・GM/GS-MAP・PRG上書き・ベンドレンジ反映）
  - その他（`.mid` 等）: SMF 形式で書き出し
- 既存ファイルに上書きする場合は `y/N` 確認が出ます。

---

## 6. 編集画面の操作（リスト / ピアノロール）

### 移動・表示切替
| キー | 機能 |
| --- | --- |
| `↑` / `↓` | イベント行の移動 |
| `←` / `→` | フィールド移動（`NOTE` / `ST` / `GT` / `VEL` 等） |
| `Ctrl+N` / `PgDn` | 次の小節へ |
| `Ctrl+B` / `PgUp` | 前の小節へ |
| `J` | 小節番号指定でジャンプ（`1`〜最終小節） |
| `Tab` / `]` | 次のトラックへ |
| `Shift+Tab` / `[` | 前のトラックへ |
| `R` | リズムマップ表示 ON/OFF（ピアノロールと切替） |
| `V` | コントローラレーン表示を巡回（VEL / PITCH / CC / OFF） |
| `Z` | ワイドビュー ON/OFF（グラフィック領域を最大高さに拡大） |
| `M` / `P` | 曲頭から再生 / 現在小節から再生 |
| `N` | 現在カーソルのノートを試聴（`KEY+` 反映） |
| `Esc` | 入力バッファ取消 → 選択解除 → トラック画面へ戻る |

### 数値入力・音名入力・微調整
| キー | 機能 |
| --- | --- |
| `A`–`G`（`NOTE` 欄） | 音名を即時入力（オクターブ維持） |
| `#`（`NOTE` 欄） | 半音上げる |
| `0`–`9`（`NOTE` 欄） | オクターブ番号を即時指定（例: `C` → `4` で `C4`） |
| `0`–`9` + `Enter`（数値欄） | 数値バッファ入力・確定（`Esc` で取消） |
| `+` / `-` | 現在フィールド値を `±1` |
| `>` / `<` | 現在フィールド値を `±10`（`NOTE` 欄では `±12` = 1オクターブ） |

※ 調号（`H` → `4:KEY` または `7:AUTO-KEY`）に応じて、シャープ／フラットの異名同音スペリングが自動で切り替わります。

### ステップ入力
| キー | 機能 |
| --- | --- |
| `Enter` | 入力バッファがあれば確定、なければノート挿入 |
| `Space` | 和音ノート挿入（`ST=0`） |
| `.` | 休符挿入（プリセット長、未選択時は1拍=`time_base`） |
| `/` | 音符長プリセットメニューを開く |
| `Ctrl+A` | 入力時の自動試聴 ON/OFF |
| `Del` / `Backspace` / `X` | イベント（または選択範囲）削除（タイミング保持） |
| `Ctrl+D` | 現在イベントを複製 |

`/`（音符長プリセット）のキー:
- `1`: 1/1　`2`: 1/2　`4`: 1/4　`8`: 1/8　`6`: 1/16　`3`: 1/32
- `d`: 付点4分（1/4.）　`e`: 付点8分（1/8.）　`t`: 8分3連（1/8T）　`s`: 16分3連（1/16T）
- `0`: `INHERIT`（直前ノートの ST/GT を引き継ぐ）

### 範囲選択・カット／コピー／ペースト
| キー | 機能 |
| --- | --- |
| `F6` | 範囲選択の開始 / 解除 |
| `F7` | 選択範囲（または現在イベント）をカット |
| `F8` | 選択範囲（または現在イベント）をコピー |
| `F9` | カーソル後ろにペースト |

### 特殊イベント挿入（`I`）
| キー | イベント |
| --- | --- |
| `p` | `PROGRAM`（音色変更） |
| `c` | `CONTROL`（コントロールチェンジ） |
| `b` | `PITCH`（ピッチベンド） |
| `t` | `TEMPO`（テンポ変更） |
| `k` | `BANK_PRG`（バンク＆プログラム） |
| `l` | `BANK_PRG_L`（バンク＆プログラム拡張） |
| `m` | `MIDI_CH`（MIDI チャンネル変更） |
| `a` | `AFTER_C`（チャンネルアフタータッチ） |
| `K` | `AFTER_K`（ポリフォニックアフタータッチ） |
| `M` | `MUSIC_KEY`（調号変更） |
| `/` | `COMMENT`（コメント） |
| `[` | `LoopStart`（ループ開始） |
| `]` | `LoopEnd`（ループ終了） |

挿入後は `GT`/`VAL` 等の各フィールドを通常どおり数値編集できます。

### 小節操作 `MEAS OP`（`:`）
| キー | 機能 |
| --- | --- |
| `i` | 現在小節の後ろに空小節を挿入 |
| `I` | 現在小節の前に空小節を挿入 |
| `d` | 現在小節を削除 |
| `c` | 現在小節をクリア |
| `y` | 現在小節をコピー |
| `p` | コピー済み小節を現在小節へペースト |
| `s` | `SameMeas`（指定小節番号の繰り返し参照）を設定 |
| `x` | `SameMeas` を実イベントへ展開 |

### 一括変換 `XFORM`（`T`）
選択範囲がある場合は選択範囲、ない場合は現在小節全体を対象に変換します（Undo 対応）。

| キー | 機能 |
| --- | --- |
| `t` | トランスポーズ（`-48`〜`48` 半音） |
| `v` | ベロシティ増減（`-127`〜`127`） |
| `r` | ベロシティランプ（例: `40-110`） |
| `g` | ゲートタイム率 `%`（`1`〜`400`） |
| `q` | クオンタイズ（グリッド tick 指定） |

---

## 7. リズムマップモード

ドラムトラック（または編集画面で `R` を押したとき）に表示される、楽器 × 16分ステップのマトリックス編集画面です。

| キー | 機能 |
| --- | --- |
| `↑` / `↓` / `←` / `→` | セルカーソル移動（楽器行 × ステップ列） |
| `Space` / `Enter` | ヒット ON/OFF 切替（サイレントセルの復帰にも対応） |
| `1` / `2` / `3` | ベロシティ段指定：`1`=弱(40) / `2`=中(80) / `3`=強(110) |
| `+` / `-` | ベロシティ段を 1 段増減 |
| `Del` / `Backspace` / `X` | セルのヒットを削除 |
| `A` | 新規ドラム楽器行を追加（MIDI ノート `0`–`127`、GM は `35`–`81`） |
| `R` | ピアノロール表示へ切替 |
| `J` / `:` | 小節ジャンプ / 小節操作 |
| `Ctrl+N` / `Ctrl+B` / `PgDn` / `PgUp` | 前後の小節へ |
| `Tab` / `Shift+Tab` / `[` / `]` | 前後のトラックへ |
| `Esc` | トラック画面へ戻る |

---

## 8. コントローラレーン＆ワイドビュー

- **`V` キー**: トラックに含まれるコントローラ種別（`VEL` / `PITCH` / 各 `CC`）のグラフ表示を順に切り替えます。末尾の次は `OFF`（ピアノロール）に戻ります。
- **`Z` キー**: ワイドビュー ON/OFF。グラフィック領域を画面いっぱいに広げ、イベントリストはカーソル行のみを表示します。

---

## 9. ピッチベンドレンジと GM/GS マップの扱い

- **ベンドレンジの自動決定優先順位**:
  1. トラック画面 `B` の手動上書き値（`1`–`24`）
  2. トラック内 RPN（Pitch Bend Sensitivity）
  3. GSD パート設定 / GS SysEx（`40 2x 10`）のベンド値
  4. フォーマット既定値（CM6 未添付の `.rcp`/`.g36` は `±12`、素の `.mid` は `±2`）
- **GS Reset 後の維持**: 曲途中に GM/GS/XG Reset SysEx が流れても、有効なベンドレンジを自動で再送して意図した `±12` 等を維持します。
- **ヘッダ表示**: 現在のマップ状態（`GM-MAP` / `GS-MAP`）と `BEND±N` が表示されます。`G` キーでマップ変換を ON/OFF できます。

---

## 10. AI アシスト（`Ctrl+E`）

現在の小節周辺を `format_measure_compact` でコンパクトにテキスト化し、伴奏生成・リハーモナイズ・続きの生成・カスタム指示を行います。  
生成結果は **制御イベント（`PROGRAM`, `CONTROL`, `PITCH`, `TEMPO` 等）を保持したまま** マージされ、ΣST（小節長）の不変条件も守られます。

### メニュー項目（`Ctrl+E`）
| キー | モード | 説明 |
| --- | --- | --- |
| `1` | `ACC`（Accompaniment） | 参照トラックに合わせて伴奏・ベース等を追加生成 |
| `2` | `REH`（Reharmonize） | 現在トラックの指定範囲をリハーモナイズ |
| `3` | `CNT`（Continue） | 指定範囲に続く小節を自然な終止まで生成 |
| `4` | `CST`（Custom） | 自由記述のプロンプトで生成 |
| `5` | `EXP-PRM` | プロンプトを `rcm98_ai_prompt.txt` へオフライン保存 |
| `6` | `IMP-JSON` | 外部エージェントが作った JSON（既定 `rcm98_ai_result.json`）を読み込んでプレビュー |

`1`〜`5` を選ぶと `開始小節-終了小節|スタイル指示` の形式でプロンプト入力欄が出ます（例: `1-4|walking bass line`）。`Enter` で実行します。

### 生成中の操作
- ステータス行に経過時間と受信バイト数が表示されます。
- キャンセルしたい場合は **`Ctrl+E` → `c`** を押します（サブプロセスも停止します）。

### プレビュー画面（生成完了後 / `6:IMP-JSON` 後）
| キー | 機能 |
| --- | --- |
| `Enter` | 空きトラックへ適用（`REH`/`CNT`/`CST` では元トラックの CH や初期制御イベントもコピー）。Undo 可 |
| `O` | 対象トラックの指定小節を上書き適用（既存の制御イベントは保持）。Undo 可 |
| `Esc` / `Q` | 破棄 |

---

## 11. 環境変数一覧（AI バックエンド設定）

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `RCM98_AI_CMD` | （未設定） | stdin→stdout で JSON を返す外部コマンド（設定時は Gemini API より優先） |
| `RCM98_AGY_EFFORT` | `low` | `scripts/ai_agy.py` 使用時の `agy --effort`（`none`/`low`/`medium`/`high`/`xhigh`/`max`） |
| `RCM98_AGY_MODEL` | （未設定） | `scripts/ai_agy.py` 使用時の `agy --model` 上書き |
| `RCM98_AGY_TIMEOUT` | （未設定） | `scripts/ai_agy.py` 使用時の `agy --print-timeout`（例: `120s`） |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | （未設定） | Gemini API バックエンド使用時の API キー |
| `RCM98_GEMINI_MODEL` | `gemini-helium` | Gemini API 使用時のモデル名 |
| `RCM98_GEMINI_TIMEOUT` | `180` | Gemini API のタイムアウト秒数 |
| `RCM98_GEMINI_THINKING` | `low` | Gemini API の `thinking_level` |

---

## 12. トラブルシューティング

- **AI エラーの詳細を見たい**: 直近のエラーは `/tmp/rcm98_ai_error.log` に出力されます。
- **音が出ない / ポートを切り替えたい**: トラック画面の `F7` で MIDI 出力ポートを確認・変更してください。
- **ベンド幅がおかしい**: トラック画面で `B` を押し、`12` または `2` を明示指定して確認してください（空 / `a` で `AUTO` に戻ります）。
- **誤って編集・AI 上書きした**: どの画面でも `U` で Undo、`Ctrl+R` で Redo できます。
- **既存ファイルの保護**: テストや実験的に書き出す際は、`F6`（SAVE AS）で別名・別ディレクトリを指定してください。

---

## 13. MCP サーバー（エージェントからのフルコントロール）

MCP（Model Context Protocol）経由で、外部 AI エージェントから **曲の作成・読込・保存・トラック設定・音符/特殊イベント編集・リズムマップ・RCM テーブル・理論解析・再生試聴** まで全 20 ツール＋3 リソースを操作できます。

### 2 つの動作モード

1. **Mode A（ヘッドレス単独）**: MCP サーバー自身が曲データと再生エンジンを保持。エージェント単体で完結します（音声は初回再生/試聴時に遅延起動）。
   ```bash
   ./rcm98-mcp.sh
   # 初期ファイルを指定する場合
   ./rcm98-mcp.sh --file path/to/song.rcp
   # 完全無音モード（テスト向け）
   ./rcm98-mcp.sh --audio null
   ```
2. **Mode B（TUI ライブ連携）**: 起動中の TUI に Unix ソケット IPC で接続し、エージェントの編集をリアルタイムに画面へ反映します（Undo 履歴も人間と共有）。
   ```bash
   # 端末1: IPC 付きで TUI を起動（既定ソケット: /tmp/rcm98.sock）
   ./rcm98.sh path/to/song.rcp --ipc
   # またはソケットパスを明示
   ./rcm98.sh path/to/song.rcp --ipc /tmp/rcm98.sock

   # 端末2 / MCP クライアント側
   ./rcm98-mcp.sh --ipc /tmp/rcm98.sock
   ```

### MCP クライアント設定例（JSON）
```json
{
  "mcpServers": {
    "rcm98": {
      "command": "/home/tanuki/kinako_work/rcm98-sequencer/rcm98-mcp.sh",
      "args": []
    }
  }
}
```
Mode B（TUI ライブ連携）で使う場合は `args` に `"--ipc", "/tmp/rcm98.sock"` を追加するか、環境変数 `RCM98_IPC_SOCKET` を指定します。

### 公開ツール一覧（21 ツール）
- **ソング・履歴**: `song_new`, `song_load`, `song_save`（既定 `overwrite=false`）, `song_info`（`sections` 含む）, `song_config`（セクションマーカー `section_op`: `list`/`set`/`remove`/`clear`/`import_suno`、一括 `sections`）, `song_history`（`undo`/`redo`）
- **トラック**: `track_config`, `track_op`（`copy`/`paste`/`clear`/`swap`/`merge`/`compare_takes`/`comp_takes`）
- **小節・一括書込**: `measure_read`（`compact`/`beats`/`events`）, `measure_write_notes`（制御保持 & ΣST不変）, `measure_op`
- **イベント・変換**: `event_insert`, `event_edit`, `event_delete`, `transform`（生 `st`/`gt` および `quantize` グリッドは **TB480** 基準: 四分=480, 十六分=120。`scale_remove` / `scale_snap` / `merge_splits` / `min_duration` / `cleanup` も利用可能。拍ベース `measure_write_notes` は不変）
- **リズム・テーブル**: `rhythm_matrix`（`read`/`edit`/`add_note`）, `rcm_table`（`rhythm_assign`/`user_sysex`）
- **再生・書き出し・理論**: `player_transport`（`ab_preview` 含む）, `player_config`（`synth_plugin`/`synth_preset`/`list_synths`/`save_to_song` 含む）, `audio_track_op`（`fit_tempo`, 区間ゲインオートメーション `gain_auto_list`/`gain_auto_add`/`gain_auto_clear`/`suno_rhythm_patch`, 2テイク `compare_takes`/`comp_takes` 含む）, `audio_render`（`.wav`/`.mp3`/`.flac`/`.ogg`、`normalize`、`stems` ステム書き出し、`synth_plugin`/`synth_preset` 指定）, `theory_analyze`（`detect_key`/`controller_lane`/`quality`/`chords`: 小節内2分割 `split_bars="auto"|"none"|"half"`、分数/オンコード `include_slash=True` 既定）

### 公開リソース（3）
- `rcm98://song/summary`
- `rcm98://track/{track}/compact/{start}-{end}`
- `rcm98://player/status`

※ `track` と `meas` は **1-based**、`event_idx` / `after_idx` / `start_idx` / `end_idx` は **0-based**（`after_idx=-1` で小節先頭挿入）です。

---

## 関連ドキュメント
- [PROJECT.md](PROJECT.md) — プロジェクト概要・フェーズ進捗
- [DESIGN.md](DESIGN.md) — 設計詳細（UI、フォーマット、再生、AI アシスト）
