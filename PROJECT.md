# RCM98風TUI MIDIシーケンサー 計画メモ

作成: 2026-12-08（天知の発案。SMU-log復元作業の流れから）

## 目的
カモンミュージック「レコンポーザ/98（RCM-PC98）」のTUI操作感を踏襲した、
現代のLinux（WS tanuki-amachi）で動くMIDIシーケンサーを作る。
動機：数値入力式（ST/GT）で効率よく打ち込める操作系が現行DAWに無く、
ピアノロール中心のUIが天知には使いにくい。

## レコンポーザーのUIモデル（踏襲対象）
- メイン画面：トラック一覧（18Trk、後期36Trk）。各行にトラック番号、
  再生モード（PLAY/MUTE等）、MIDIチャンネル、トラック名、データ量などを表示。
  画面下部にファンクションキーのメニュー、テンポ・小節位置・タイムベース表示。
- TRACK SETTING画面：トラックごとのMIDIチャンネル、音色（プログラム）、
  ST+（ステップずらし）、キートランスポーズ等の設定。
- 編集画面：トラック×小節単位のイベントリスト表示。各イベントは
  音名（または特殊イベント名）＋ST（ステップタイム）＋GT（ゲートタイム）
  ＋ベロシティを数値で表示・入力する「ST/GT式」が核。
- 特殊イベント：テンポ、プログラムチェンジ、コントロールチェンジ、
  ユーザーエクスクルーシブ、Same Measure（前小節繰り返し）、ループ等。
- リズムトラック：パターンベースの専用編集。
- 操作はテンキー＋ファンクションキー中心、マウス不要。レスポンスの速さが評価点だった。
- 仕様値：タイムベース48（後期480）、RCP形式（.rcp/.r36/.g36、制御ファイル.cm6/.gsd）。

## 手元にある資産
- RCPパーサ：rcm2smf（shingo45endo、MIT）の rcm_converter.js に形式の実装知見が揃っている
  （~/workspace/smu-log/tools/rcm2smf/）。ValleyBell rcp2mid の RCPFormat.txt も仕様資料になる。
- テストデータ：SMU-logから復元した実RCP 15ファイル＋変換済みSMF（~/workspace/smu-log/）。
- 参考実装：STed2（レコンポーザクローン、ソース公開・UNIX移植あり）。挙動の参照用。

## 実装候補
- Rust + ratatui（TUI）＋ midir（ALSA MIDI出力）：単一バイナリ、天知のRust経験（NestIME）と合う。
- Python + curses/textual ＋ mido：試作が速い。本実装への移植前提でも可。
- 再生系：ALSAシーケンサ経由で FluidSynth（SoundFont）または外部音源（SC-88実機は押入れ保管中）。

## 段階計画（案）
1. Phase 1：RCP/SMF読み込み＋トラック画面表示＋再生（TUIの骨格と再生系を先に固める）
2. Phase 2：編集画面（ST/GT数値入力、ノート／特殊イベントの追加・変更・削除、小節操作）
3. Phase 3：保存（SMF書き出し、可能ならRCP書き出し）、TRACK SETTING、リズムトラック

## 進捗
- Phase 1：完了・検証済み（2026-12-08）。
- Phase 2：実装・検証済み（2026-12-08）。ST/GT/VEL/音名のフィールド編集、
  ノート挿入・削除（ST合算／ダミー置換）、トラック設定（CH/KEY/ST+/メモ/ミュート）、
  SMF書き出し（Wキー）。書出はSMFのみとし、RCP書き出しは後段で再判断（天知の決定）。
  自動チェックは tests/check_phase2.py（§9-3往復テストを含む）。
- Phase 3a：リズムマップ（マトリックス）表示を実装・検証済み（2026-12-08）。
  自動チェックは tests/check_rhythm.py。
- Phase 3b：リズムマップ編集を実装・検証済み（2026-12-09、設計は DESIGN.md §14）。
  自動チェックは tests/check_phase3b.py。

## 未決
- 実装言語（Rust本実装か、Python試作先行か）
- 対象フォーマット（読み：RCP＋SMF／書き：SMFのみかRCPもか）
- 再生音源の既定（FluidSynth内蔵か、外部MIDI機器前提か）
- Phase 4：コントローラレーン（Vキー巡回、VEL/PITCH/CC のグラフ表示）と
  リスト表示改善（CC名・ベンド半音換算・RPN意味表示）を実装・検証済み
  （2026-12-09、設計は DESIGN.md §15）。自動チェックは tests/check_lane.py。
  五線譜表示は見送りが確定（2026-12-09）。
- ワイドビュー（Zキー、グラフィック領域に全高を渡しリストはカーソル行
  のみ）を実装・検証済み（2026-12-09、DESIGN.md §16）。別ウインドウ化は
  しない（統合型を維持、天知の判断）。
- GSサポート（GS-MAP）：曲種判定でMT-32変換をGS曲・素のSMFにかけない
  よう分離し、GSDのパート音色を初期プログラムとして注入、バンクセレ
  クト除去までを実装・検証済み（2026-12-09、DESIGN.md §17）。自動
  チェックは tests/check_gs_map.py（フィクスチャはGRAD94）。
- Phase 5（作曲・編集の必須基盤）：新規ソング作成（引数なし起動/`N`）、
  曲ヘッダ設定（`H`: タイトル/テンポ/拍子/調号/TB/PlayBias）、TUI 内
  Load（`L`）/Save As（`F6`）/未保存確認、小節操作（`:` 挿入/削除/
  クリア/コピペ）＋小節ジャンプ（`J`）、特殊イベント挿入（`I`）＋
  `TEMPO`/`BANK_PRG`/`MIDI_CH`/`AFTER_C`/`AFTER_K` のフィールド編集、
  範囲選択・カット/コピー/ペースト（`F6`–`F9`）・行二重化（`Ctrl+D`）・
  Undo/Redo（`U`/`Ctrl+R`）を実装・検証済み（2026-12-26、DESIGN.md §18）。
  自動チェックは tests/check_phase5.py（80×25 TUI E2E を含む）。
- Phase 6（RCM98式高速ステップ入力・一括変換・トラック管理強化）：
  音符長プリセット（`/`）、直前値引き継ぎ／和音（`Space`）／休符（`.`）、
  `±10`（NOTE上 `±12` オクターブ）調整（`<`/`>`）、入力時自動試聴（`Ctrl+A`）、
  一括変換（`T`: トランスポーズ／VEL増減・ランプ／ゲート率％／クオンタイズ）、
  トラック管理（`Space`: SOLO、`D`: コピー／ペースト／クリア／スワップ／マージ）
  を実装・検証済み（2026-12-26、DESIGN.md §19）。自動チェックは
  tests/check_phase6.py。
- Phase 7（再生体験の強化・既存ギャップ解消）：再生中リアルタイム MUTE/SOLO、
  区間ループ再生（`Ctrl+L`）、メトロノームクリック（`Ctrl+K`）、MIDI 出力ポート
  切替 UI（`F7`）、編集画面の再生位置カーソル縦線表示、GS 曲ヘッダの `BEND±`
  表示＋80桁ヘッダ短縮、SMF インポート時の SysEx 保持（GS 判定有効化）、
  リズムマップの新規ドラム楽器追加（`A`）を実装・検証済み（2026-12-26、
  DESIGN.md §20）。自動チェックは tests/check_phase7.py。
- Phase 8（RCP/G36 書き出し・構造イベント保持・RCM固有テーブル編集）：
  `format_rcp_export.py`（`.rcp`/`.r36` 4B および `.g36` 6B バイナリ書き出し）、
  `SameMeas`/`LoopStart`/`LoopEnd` の構造保持・展開・往復保存、トラック画面
  `F6` Save As での拡張子別自動書出（`.mid`/`.rcp`/`.g36`）、`F8` リズムアサイン
  ＆ユーザーSysEx テーブル編集を実装・検証済み（2026-12-26、DESIGN.md §21）。
  自動チェックは tests/check_phase8.py（既存コーパス34曲の非破壊往復一致を含む）。
- GemJam Music Skills 導入・理論統合：`googlecreativelab/agent-skills` の
  `gemjam/skills/`（8スキル）を `.agents/skills/` に導入し、
  `symbolic-midi-and-theory` を Python 移植した `rcm98/theory.py`（異名同音
  スペリング・Krumhansl-Schmuckler 調性検出・コンパクト表現）を統合
  （2026-12-26、DESIGN.md §22）。自動チェックは tests/check_theory.py。
- AI アシスト（Gemini 伴奏生成・リハーモナイズ）：`rcm98/ai_assist.py`
  （`format_measure_compact` 複数小節コンテキスト化、Gemini Interactions API
  `google-genai` 構造化出力、ΣST不変 ST/GT 変換、オフラインプロンプト出力）と
  `Ctrl+E` メニュー＋非同期プレビュー UI（空きトラック出力／Undo対応上書き）
  を実装・検証済み（2026-12-26、DESIGN.md §23）。自動チェックは
  tests/check_ai_assist.py。
- フルコントロール MCP サーバー＆ TUI ライブ IPC 連携：公式 `mcp` SDK 2.x
  （`MCPServer` / stdio）と共通コントローラ `rcm98/controller.py`（全21ツール＋
  3リソース）、Unix ソケット IPC `rcm98/ipc.py`（`main.py --mcp-ipc`）を実装・
  検証済み（2026-12-27、DESIGN.md §24）。自動チェックは tests/check_mcp.py・
  tests/check_mcp_ipc.py。
- オフライン・サウンドレンダリング：`rcm98/render.py`（再生忠実一時 SMF＋
  FluidSynth＋`ffmpeg` による `.wav`/`.mp3`/`.flac`/`.ogg` 出力、ピークノーマライズ、
  トラック別ステム出力）、TUI `F6` Save As 非同期書き出し、MCP `audio_render`
  ツールを実装・検証済み（2026-12-27、DESIGN.md §25）。自動チェックは
  tests/check_render.py。
