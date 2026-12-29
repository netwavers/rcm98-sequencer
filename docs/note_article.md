# Python + curses で「レコンポーザ/98」風 MIDI シーケンサーを自作し、フルコントロール MCP ＆ TUI ライブ IPC 連携まで実装した技術記録

![RCM98 × Kurele-chan Session](note_header.png)

> **注記**: 本記事は初期 MCP 実装（20 ツール）時点の記録です。最新の 24 ツール仕様（Audio Track、音声リターン型 3 バンド EQ ミキサー、シンセプラグイン、GSD/CM6 エディタ & Bake-to-Track を含む）は [README.md](../README.md) と [MANUAL.md](../MANUAL.md) を参照してください。

## 1. 動機：なぜ現代の Linux ターミナルに RCM98 を作ったのか

現代の DAW はピアノロール＋マウス操作が主流ですが、かつて PC-9801 で広く使われたカモンミュージック **「レコンポーザ/98（RCM-PC98）」** の **ST/GT 数値入力式** には、今でも色褪せない強みがあります。

- 1 イベントを `(音名/コマンド, ST, GT, VEL)` の 4 値で表現する簡潔さ
- 80×25 テキスト画面・マウス不要・キーボード完結の低レイテンシ操作
- 曲構造（小節・ステップ・特殊イベント）がそのまま数値列として見える透明性

そして作り進めるうちに気づいたのが、**「構造が数値とテキストで完結しているシーケンサーは、LLM や MCP エージェントにとっても極めて扱いやすい」** という事実でした。

本記事では、Python（`curses` + `mido` + `python-rtmidi` + FluidSynth）で作った **RCM98 風 TUI MIDI シーケンサー** の設計と、**フルコントロール MCP サーバー＋TUI ライブ連携（IPC）** の実装ポイントをまとめます。

---

## 2. 全体アーキテクチャ：4 層分離と共通コントローラ

![RCM98 Architecture](architecture.png)

最初から「UI（`curses`）をモデルと再生系から完全に切り離す」4 層構造を徹底しました。結果として、後から MCP サーバーを載せる際も `curses` を一切 import せずに全機能をそのまま公開できています。

```text
+-------------------------------------------------------------------+
|                      External AI Agent / CLI                      |
|               (Antigravity / Claude / Custom MCP Client)          |
+----------------------------------+--------------------------------+
                                   | MCP (stdio JSON-RPC, 20 tools + 3 resources)
                                   v
+-------------------------------------------------------------------+
|             rcm98/mcp_server.py (MCPServer / mcp 2.x)             |
|         Mode A (Headless)                Mode B (Live TUI)        |
+------------------+-----------------------------------+------------+
                   | direct call                       | AF_UNIX JSON-RPC
                   |                                   | (/tmp/rcm98.sock)
                   v                                   v
+--------------------------------------+   +------------------------+
|    rcm98/controller.py               |   | rcm98/ipc.py           |
|    SessionController                 |<--| IpcServer (recv thread)|
|    - 1-based track/meas boundary     |   |   -> queue.Queue       |
|    - UndoStack / overwrite guard     |   |   -> App._poll_ipc()   |
|    - lazy FluidSynth / MIDI init     |   |      (curses main loop)|
+------------------+-------------------+   +-----------+------------+
                   |                                   |
                   +-----------------+-----------------+
                                     | shared Song / UndoStack / Player
                                     v
+-------------------------------------------------------------------+
|  Core Layers (curses-free)                                        |
|  - rcm98/model.py      : Song / Track / ST-GT events / UndoStack  |
|  - rcm98/format_rcp*.py: .rcp(4B) / .g36(6B) 読込・書出・構造保持  |
|  - rcm98/format_smf*.py: .mid (SMF Format 1) 読込・書出           |
|  - rcm98/theory.py     : 異名同音スペリング / K-S 調性検出 / 圧縮  |
|  - rcm98/ai_assist.py  : コンパクト記譜 / 制御保持マージ / CLI連携 |
|  - rcm98/rhythm.py     : 16分ステップマトリックス                  |
|  - rcm98/player.py     : マルチスレッド再生 / MT-32・GS変換 / RPN  |
+----------------------------------+--------------------------------+
                                   | ALSA MIDI / mido
                                   v
                     FluidSynth (GM SoundFont) / 外部音源
```

ポイントは **`SessionController`（`rcm98/controller.py`）** をハブにしている点です。
Mode A（ヘッドレス単独 MCP）でも Mode B（稼働中 TUI へのライブ反映）でも、まったく同じ 20 ツール・同じバリデーション・同じ `UndoStack` が動きます。

---

## 3. 技術ポイント①：`.RCP` / `.G36` の構造保持と ΣST 不変条件

RCM のイベント列は「各イベントが次のイベントまでの待ち時間 `ST`（Step Time）を持つ」相対時間表現です。
ここで最も壊れやすいのが **小節長の整合性（ΣST 不変条件）** と **制御イベントの消失** です。

- あるイベントを削除したり AI 生成ノートで上書きしたとき、小節内の `ΣST` が変わると、それ以降の全小節の拍頭が他トラックとズレます。
- また、ノートだけを小節へ上書きすると、小節先頭に入っている `PROGRAM`（音色）や `CONTROL`（ボリューム・パン等）が消えてしまいます。

そこで `rcm98/ai_assist.py` では、既存の非ノートイベント（`cmd >= 0x80`）を元の tick 位置で抽出し、新しいノート列とマージしたうえで `ST` を再計算しています。同一 tick では **制御イベントをノートより必ず手前（`kind_order=0`）に並べる** のがミソです。

```python
def merge_notes_with_controls(song: model.Song, orig_measure: list,
                              notes: list) -> list:
    nominal = model.nominal_measure_ticks(song)
    total = max(nominal, model.measure_ticks(orig_measure))
    tb = max(1, song.time_base)

    items = []  # (pos, kind_order, seq, event)  0=control, 1=note
    pos = 0
    for seq, ev in enumerate(orig_measure):
        if ev[0] >= 0x80 and ev[0] not in (model.MEAS_END, model.TRACK_END):
            items.append((pos, 0, seq, tuple(ev)))
        pos += model.effective_st(ev)

    for n in notes:
        npos = max(0, min(total - 1, int(round(n["startBeat"] * tb))))
        gt = max(1, int(round(n["durationBeats"] * tb)))
        items.append((npos, 1, len(items), (int(n["pitch"]), 0, gt, int(n["velocity"]))))

    items.sort(key=lambda x: (x[0], x[1], x[2]))
    # 隣接イベントの差分 (next_pos - pos) から ST を再計算し、末尾で total に一致させる
```

これにより、AI によるリハーモナイズや MCP 経由の `measure_write_notes` を何度実行しても、音色・パン・ボリュームを保ったまま小節境界が一切ズレません。

また `.rcp`（4 バイトイベント）／`.g36`（6 バイトイベント）のバイナリ書き出しでは、`SameMeas`（前小節参照）や `LoopStart` / `LoopEnd`、複数レコードにまたがる `0xF7` 継続イベントも保持したまま出力し、既存コーパス 34 曲での非破壊往復一致を確認しています。

---

## 4. 技術ポイント②：ピッチベンドレンジ「±12 vs ±2」と GS Reset の罠

昔の RCM 曲を現代の GM 音源（FluidSynth 等）で鳴らすと、ギターのチョーキングやシンセのベンドが異様に浅く聞こえることがあります。

- **現代の DAW / GM 音源の既定値**: ±2 半音
- **当時の RCM98（MT-32 / GS 資産）の多く**: ±12 半音前提

さらに厄介だったのが、曲の途中で **GS Reset SysEx**（`F0 41 10 42 12 40 00 7F 00 41 F7`）が流れるケースです。再生開始前に RPN で ±12 を送っておいても、曲中 tick=0 付近の GS Reset で FluidSynth が ±2 に初期化されてしまいます。また、GS 固有の Part BEND Pitch Control SysEx（アドレス `40 2x 10`）は純 GM 音源では無視されます。

そこで再生エンジン（`rcm98/mt32gm.py` / `rcm98/player.py`）に以下を入れました。

1. **4 段階の優先順位でベンド幅を決定**: 手動上書き（`B` キー） ＞ トラック内 RPN ＞ GSD / GS SysEx ＞ フォーマット既定（`.rcp`/`.g36` は ±12、素の `.mid` は ±2）
2. **GS パートベンド SysEx のリアルタイム RPN 変換**:

```python
def parse_gs_bend_sysex(data):
    """Roland GS Part BEND Pitch Control: F0 41 10 42 12 40 2x 10 <64+semis> <cs> F7"""
    b = bytes(data)
    if (len(b) >= 10 and is_gs_sysex(b) and b[4] == 0x12
            and b[5] == 0x40 and (b[6] & 0xF0) == 0x20 and b[7] == 0x10):
        part = b[6] & 0x0F
        ch = 9 if part == 0 else (part - 1 if part < 10 else part)
        semis = max(0, min(24, b[8] - 64))
        return ch, semis
    return None
```

3. **Reset SysEx 検出直後の自動再送**: 再生ストリーム中で GM/GS/XG Reset を送信した直後に `_send_init_bends()` を再送（再帰防止フラグ `_in_setup` 付き）して、意図したベンド幅を維持します。

---

## 5. 技術ポイント③：LLM 向けコンパクト記譜と API キー不要の CLI 駆動

音楽理論コア（`rcm98/theory.py`）には、Google Creative Lab の GemJam Skills から移植した以下の機能を入れています。

- **Krumhansl-Schmuckler 法による調性自動検出**（ドラム CH10・無音イベントを除外して 24 調とピアソン相関を計算）
- **調号連動の異名同音スペリング**（`B#3` / `Cb4` のオクターブ境界補正込み）
- **トークン効率の高いコンパクト記号表現（`format_measure_compact`）**

AI へ渡すコンテキストは、生 MIDI ではなく以下のようなコンパクト記譜に圧縮します。

```text
Song: "NEON 98 BREEZE" | Tempo: 120 BPM | TimeSig: 4/4 (4 beats/bar) | Key: F (detected: Dm, r=0.82)
Target Range: Meas 1-4 (4 bars)
- TRK2 [Square Lead] (CH2, PRG 80 Lead 1 (square)):
  Bar 1: F5@0:0.75 v104, D5@0.75:0.5 v96, C5@1.5:0.5 v98, A4@2:0.75 v94, D5@3:0.854 v102
  Bar 2: Db5@0:1 v104, E5@1:0.5 v98, G5@1.5:1 v108, E5@2.75:0.5 v96, Db5@3.5:0.458 v92
```

さらにバックエンドは Gemini API だけでなく、環境変数 `RCM98_AI_CMD` で任意の外部 CLI（stdin でプロンプトを受け取り、stdout に JSON を返すコマンド）を差し替え可能にしました。例えば Antigravity CLI（`agy`）を噛ませるアダプタを使えば、API 無料枠を消費せずに構造化 JSON 生成が動きます。

```bash
# Antigravity CLI (agy) 駆動で起動（./rcm98.sh なら自動設定）
RCM98_AI_CMD=".venv/bin/python scripts/ai_agy.py" .venv/bin/python main.py song.rcp
```

---

## 6. 技術ポイント④：フルコントロール MCP（20 ツール）＆ curses スレッド安全な IPC

「シーケンサーの中から AI を呼ぶ」だけでなく、逆に **AI エージェントからシーケンサー全体を操作できる** ように、公式 Python `mcp` SDK 2.x（`MCPServer` / stdio）でフルコントロール MCP サーバーを構築しました。

### 公開ツール（20 ツール）＋リソース（3）
ツール数を闇雲に増やすとエージェントのコンテキストを圧迫するため、同系統の操作を `op` 引数で集約しています。外部境界は人間にも自然な **1-based**（`track`, `meas`）、イベント位置のみ `after_idx=-1`（小節先頭挿入）を扱えるよう **0-based** に統一しました。

- **ソング・履歴 (6)**: `song_new`, `song_load`, `song_save`（既定 `overwrite=False` で既存ファイル保護）, `song_info`, `song_config`, `song_history`（`undo`/`redo`）
- **トラック (2)**: `track_config`（再生中ライブ MUTE/SOLO 対応）, `track_op`（`copy`/`paste`/`clear`/`swap`/`merge`）
- **小節・一括書込 (3)**: `measure_read`（`compact`/`beats`/`events`）, `measure_write_notes`（制御保持 & ΣST 不変）, `measure_op`
- **イベント・変換 (4)**: `event_insert`（NOTE/CHORD/REST/特殊イベント全種）, `event_edit`, `event_delete`, `transform`（`transpose`/`vel_offset`/`vel_ramp`/`gate_ratio`/`quantize`）
- **リズム・RCM テーブル (2)**: `rhythm_matrix`（16 分マトリックス読込・一括編集）, `rcm_table`（リズムアサイン / ユーザー SysEx）
- **再生・理論 (3)**: `player_transport`（`play`/`pause`/`resume`/`stop`/`audition_note`）, `player_config`, `theory_analyze`（`detect_key`/`controller_lane`）
- **MCP Resources (3)**: `rcm98://song/summary`, `rcm98://track/{track}/compact/{start}-{end}`, `rcm98://player/status`

### Mode B（TUI ライブ連携）で curses を壊さない設計
`curses` はスレッドセーフではないため、IPC の受信スレッドから直接 `Song` や画面を触ると描画崩れやクラッシュの原因になります。

そこで `rcm98/ipc.py` の `IpcServer` は **「リクエストを `queue.Queue` に積んで `threading.Event` で完了を待つだけ」** に徹し、実際のコマンド実行は `App.run()` の 50 ms メインループ上で行います。

```python
# rcm98/app.py (curses メインスレッド)
while self.running:
    self._poll_ipc()        # IpcServer.queue をドレインし、SessionController.dispatch() を実行
    self._follow_playback()
    self._poll_ai_result()
    self._draw()            # 変更直後に即座に画面へ反映
    key = self._read_key()
    if key != -1:
        self._handle_key(key)
```

この構成のおかげで：
- `curses` との競合が原理的に発生しない
- MCP からの編集が最大 50 ms 以内に目の前の TUI 画面へ反映される
- 人間が `U` キーで Undo すると、直前に AI が MCP 経由で行った編集をそのまま巻き戻せる

MCP クライアント側の設定もラッパースクリプト 1 本で済みます（`stdout` は JSON-RPC 専用に保ち、FluidSynth 起動ログ等はすべて `stderr` へ逃がしています）。

```json
{
  "mcpServers": {
    "rcm98": {
      "command": "/path/to/rcm98-sequencer/rcm98-mcp.sh",
      "args": ["--ipc", "/tmp/rcm98.sock"]
    }
  }
}
```

### 実際に MCP 経由で作曲・ライブアレンジしてみた流れ
Mode A で `song_new` → `track_config` → `event_insert`（音色・ボリューム・パン）→ `measure_write_notes`（E.Piano / Square Lead / Finger Bass）→ `rhythm_matrix`（16 分ドラム）→ `song_save` と叩いて 8 小節の `.rcp` / `.g36` / `.mid` を生成。

その曲を `./rcm98.sh out/mcp_demo.rcp --ipc` で開いた状態で Mode B 接続し、目の前の TUI へ **TRK 5（Crystal 16 分アルペジオ）** と **TRK 6（Synth Brass スタブ）** を流し込み、`transform(op="vel_ramp")` でクレッシェンドをかけ、`player_config(loop_range="1-8")` までリアルタイムに反映できました。

*(ここに Mode B で TRK 5 / 6 が追加された TUI 画面のスクリーンショットを挿入)*

---

## 7. 応用：ハード音源不要、Suno MCP を「AI 音源モジュール」として使う

従来のレコンポーザ環境でリッチな音を得るには、SC-88 や MU80 といったハードウェア音源、あるいは大容量の SoundFont / VST 音源が欠かせませんでした。ところが MCP 経由で Suno とつなぐと、面白い役割分担が成立します。

- **RCM98 側**: 音程・リズム・コード・展開を ST/GT で緻密に組む「純粋なスコア・エディタ」（手元は軽量な FluidSynth や無音チェックだけでも動作）
- **Suno 側**: 書き出した `.mid` をスタジオ品質の演奏・ミックスで鳴らしてくれる **「超高性能 AI 音源モジュール（兼スタジオバンド）」**

Suno MCP では以下の流れでローカルの MIDI ファイル（256 KB 以下）をそのまま送信できます。

```text
1. midi-upload-create        -> upload_url / upload_fields / midi_upload_id を取得
2. multipart/form-data POST  -> upload_url へ .mid を送信（HTTP 204）
3. midi-upload-complete      -> midi_upload_id を確定
4. audio-create              -> midi_upload_id + description（instrumental: true）で演奏生成
```

実際に先ほど MCP 経由で作った `out/mcp_demo.mid`（わずか 2.2 KB）を Suno MCP（`v6.1-wild`）へ送ってみたところ、8 小節のスコアに忠実なショート版（約 16 秒）と、フル展開されたスタジオミックス版（約 90 秒）の 2 本がそのまま生成されました。

プロンプト（`description`）を変えるだけで、**同じ 1 つの `.mid` を「90 年代フュージョン」「オーケストラ」「アコースティックバンド」のように瞬時に音源ごと差し替えられる** のは、ハード音源にはない強みです。さらに逆方向の `audio-midi` を使えば、Suno の演奏から MIDI を抽出して RCM98 に戻し、ST/GT で細かく直し直すこともできます。

---

## 8. おわりに

30 年以上前の PC-98 シーケンサーが持っていた「音楽データを明快な数値イベント列として扱う」設計思想は、現代の LLM / MCP によるプログラム的・対話的な作曲支援と驚くほど相性が良いものでした。

今後は MCP 経由のマルチトラック一括生成や、プレビュー内での部分試聴なども広げられそうです。レトロ UI の操作感と AI エージェントの協業に興味がある方の参考になれば嬉しいです。
