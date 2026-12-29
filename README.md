# rcm98-sequencer

カモンミュージック「レコンポーザ/98（RCM-PC98）」の **ST/GT 数値入力式** 操作感を現代の Linux ターミナル（80×25 対応・キーボード操作完結）で再現した、TUI MIDI & Audio Track シーケンサーです。

![RCM98 Architecture](docs/architecture.png)

## 主な機能

- **RCM98 式 ST/GT 編集＋グラフィカル表示**
  - ピアノロール／リズムマップ（CH10 マトリックス）／コントローラレーン（VEL・PITCH・CC）を数値リストと連動表示（`Z` ワイドビュー対応）
  - 音符長プリセット、和音（`ST=0`）・休符入力、範囲編集、小節操作、`SameMeas`/`LoopStart`/`LoopEnd`、一括変換（トランスポーズ／ベロシティ／ゲート率／クオンタイズ）、Undo/Redo
- **RCP / R36 / G36 / SMF & GSD / CM6 エディタ**
  - `.rcp` / `.r36` / `.g36` / `.mid` の読込・書出、制御ファイル（`.cm6` / `.gsd` / `.mtd`）対応
  - **非破壊 GSD / CM6 コントロールファイルエディタ（`F8`→`3`/`4`）**: 予約領域や CM6 ユーザー音色を壊さず編集・保存、再生／レンダーへ即時反映。差分のみの個別 Roland DT1 SysEx ＋ PC/CC/RPN をトラックへ埋め込む **Bake-to-Track（`B`）** で 1 ファイル完結化にも対応
  - MT-32 / GS 楽曲の GM 音源（FluidSynth）再生向け自動マップ（`G` キー切替・ベンドレンジ自動復元）
  - **GM / MT-32 / DRUM 統一楽器一覧ピッカー**：メイン画面（`PRG` 列）および編集画面から `O` キーで全 128 音色を検索・カテゴリ移動・ライブ試聴・選択（`Enter`: 実 `PROGRAM` 書込 / `Ctrl+O`: 一時 Override）
  - **日本語（UTF-8 / IME）入力対応**：曲タイトル・トラックメモ・ファイル名で日本語の入力・表示・RCP/SMF 往復が可能（`wcwidth` 幅安全描画）
- **音声リターン型ミキサー & シンセプラグイン（`F`/`Tab`, `F9`）**
  - 単一 `libfluidsynth.so.3` インスタンスからトラック別 Dry＋独立 Reverb/Chorus を分離取得し、`200Hz / 1kHz (Q=0.707) / 4kHz` の DF2T 3 バンド EQ（C 高速化＋Python フォールバック）でリアルタイムとオフラインの完全一致を実現
  - `FluidR3 GM` / `GeneralUser GS` / `TimGM6mb` や外部サブプロセスプラグインをライブ切替（曲サイドカーへの保存対応）
- **Audio Track サポート（Suno ステム同期・ミックスダウン）**
  - MIDI トラックとは別枠の `A1, A2...` として統合管理（バイナリ互換性を維持するサイドカー JSON `<stem>.rcm98.json` 保存）
  - `ffmpeg` デコード + `numpy` / `sounddevice` リアルタイムミキサー（ライブ MUTE/SOLO・Gain・Pan・負オフセット頭出し・レイテンシ補正・区間ループ同期）
  - 10 ms ピークキャッシュによる波形ビュー＋クリップ数値編集画面
  - フォルダ一括インポート（Suno ステム読み込み）、`ffmpeg` による MIDI＋Audio オフラインミックスダウン＆ステム出力（`.wav` / `.mp3` / `.flac` / `.ogg`）
- **無料ローカル Audio → MIDI 変換 & 外部 `.mid` 取り込み**
  - Spotify `basic-pitch`（ONNX、隔離 `.venv-a2m` 連携・ポリフォニック対応）
  - 内蔵純 `numpy` 単音 YIN ピッチ検出（Vocals / Bass / Lead）
  - 内蔵純 `numpy` 3 帯域スペクトルフラックス・ドラムオンセット検出（Kick / Snare / HiHat → CH10）
  - 外部 CLI フック（`RCM98_A2M_CMD`）および外部 `.mid` 空きトラック取り込み（`time_base` 自動変換・空きトラック自動追加）
- **AI アシスト & フルコントロール MCP サーバー / TUI ライブ IPC**
  - `Ctrl+E` AI 伴奏生成・リハーモナイズ（Gemini Interactions API / `RCM98_AI_CMD` / ファイル往復）
  - 公式 Python `mcp` SDK 2.x による stdio MCP サーバー（24 ツール + 3 リソース）と Unix ソケット IPC ライブ連携（`--mcp-ipc`）

## 必要環境・セットアップ

### システムパッケージ（Ubuntu / Debian 例）
```bash
sudo apt install fluidsynth ffmpeg libportaudio2 fluid-soundfont-gm gcc
```

### Python 環境（本体 `.venv`）
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 任意：ローカルポリフォニック Audio → MIDI（`.venv-a2m`）
`basic-pitch` を利用する場合は、Python 3.11 ベースの隔離環境を作成します（未導入でも内蔵 YIN / ドラム検出は動作します）。
```bash
python3.11 -m venv .venv-a2m
.venv-a2m/bin/pip install --upgrade pip
.venv-a2m/bin/pip install "basic-pitch[onnx]"
```

## クイックスタート

```bash
# 新規ソングで起動
./rcm98.sh

# 既存ファイルを開いて起動（.rcp / .r36 / .g36 / .mid）
./rcm98.sh path/to/song.rcp

# MCP ライブ連携（IPC）付きで起動
./rcm98.sh path/to/song.rcp --ipc

# ヘッドレス MCP サーバー起動
./rcm98-mcp.sh --audio auto
```

## ドキュメント

- [MANUAL.md](MANUAL.md) — 操作マニュアル・キーリファレンス
- [DESIGN.md](DESIGN.md) — 設計書（Phase 1〜8、MCP/IPC、オフラインレンダリング、Audio Track Phase A1〜A4、シンセプラグイン＆3バンド EQ ミキサー、GSD/CM6 エディタ）
- [PROJECT.md](PROJECT.md) — 計画メモ・進捗履歴
- [docs/note_article.md](docs/note_article.md) — 実装技術記事ドラフト

## ライセンス

`rcm98-sequencer` は **GNU General Public License v3.0 (GPL-3.0)** のもとで公開されています。詳細は [LICENSE](LICENSE) を参照してください。

`Copyright (c) 2026 netwavers`

### サードパーティ謝辞・参照元

- **shingo45endo/rcm2smf**（MIT License）— RCP / R36 / G36 展開および `.cm6` / `.gsd` 変換ロジックの移植元
- **ScummVM**（GPL）— MT-32 → GM プログラム変換テーブル（`rcm98/mt32gm.py`）および MT-32 プリセット音色名（`rcm98/instnames.py`）の出典
- **外部／任意ランタイム** — FluidSynth（LGPL-2.1）、FFmpeg、Spotify `basic-pitch`（Apache 2.0）
