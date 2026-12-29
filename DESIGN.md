# RCM98風TUI MIDIシーケンサー 設計書 v1.2

状態： 確定（2026-12-08、天知との壁打ちで §10 の主要事項を全て決定）。
作成： 2026-12-08
変更履歴： v1.1（2026-12-08）Phase 2 実装に伴い §11 を追加し、§10-3 を決定済みに更新。

## 1. 目的と非目的

### 目的
- カモンミュージック「レコンポーザ/98（RCM-PC98）」の操作感、特に
  **ST/GT数値入力によるステップ編集**と**トラック一覧を基点とする画面遷移**を、
  現代のLinux（WS tanuki-amachi、Ubuntu）上で動くTUIシーケンサーとして再現する。
- **本作の独自要素（天知が一番作りたかったもの）： 編集画面のグラフィカル表示。**
  本家レコンポーザーも類似ソフト（STed2等）も、編集画面は数値イベントリストのみで、
  ノートの配置を図として見る手段がなかった。本作では編集画面にグラフィカル表示を
  持たせ、数値編集と連動させる（§3.3）。
- 既存のRCPファイル（SMU-log復元分15件を含む）を読み込んで表示・再生・編集でき、
  SMFとして書き出せること。

### 非目的（やらないこと）
- ピアノロール／マウス中心の編集UIは作らない（現行DAWとの差別化点であり、天知の不満の源）。
- オーディオ録音・ミキサー・プラグイン（VST等）は扱わない。MIDI専用。
- 当面は天知個人用。配布・製品化は前提にしない（ただし設計は後から公開できる程度に清潔に保つ）。

## 2. 対象フォーマット仕様（実測ベース）

rcm2smf のパーサ実装（手元で検証済み）から確定している RCP 形式の骨格：

### 2.1 ファイルヘッダ
- ID文字列 `RCM-PC98V2.0(C)COME ON MUSIC`（G36は `COME ON MUSIC RECOMPOSER RCP3.0`）
- タイトル 64バイト、メモ 12行×28バイト
- タイムベース（24/48/72/96/120/144/168/192/240/480）、テンポ、拍子（分子/分母）、調号、PlayBias
- 制御ファイル名（CM6／GSD）の参照を保持する
- トラック数（0指定＝18、F系＝36）
- リズムアサイン 32件（名前14バイト＋ノート番号＋ゲートタイム）
- ユーザーエクスクルーシブ 8件（メモ24バイト＋データ24バイト）

### 2.2 トラックヘッダ（44バイト）
- トラック番号、トラックタイプ、MIDIチャンネル（-1＝OFF）、キーシフト、
  ST+（ステップシフト、-99〜+99）、モード（再生／ミュート等）、メモ 36バイト

### 2.3 イベント（固定4バイトレコード）
`[イベント種別, ST, GTまたはパラメータ1, ベロシティまたはパラメータ2]`
- ノート： 種別＝ノート番号、ST＝ステップタイム、GT＝ゲートタイム、VEL
- 特殊イベント（種別コード）： PROGRAM 0xEC、CONTROL 0xEB、PITCH 0xEE、
  AFTER_C 0xEA、AFTER_K 0xED、TEMPO（相対）0xE7、MIDI_CH 0xE6、
  UsrExc 0x90–0x97、TrExcl 0x98、BankPrg 0xE1/0xE2、
  LoopStart 0xF9、LoopEnd 0xF8、SameMeas 0xFC、MeasEnd 0xFD、TrackEnd 0xFE、
  MusicKey 0xF5、Comment 0xF6
- 小節は MeasEnd で区切られ、SameMeas は前小節の複写指示。再生・変換時に展開する。

### 2.4 SMF
- 読み書きとも Format 0/1 対応。内部タイムベースと異なる場合は変換して保持する（§5）。

## 3. 画面仕様

端末は 80×25 以上を前提（PC-98のテキスト画面の情報密度を基準にする）。全画面は3種。

### 3.1 メイン画面（トラック画面）
```
 RCM98-SEQ  [HEAVEN              ] TB:48  TEMPO:120  KEY:C   4/4   MEAS:001
 TRK  MODE  CH  ST+  KEY  MEMO                          SIZE
   1  PLAY   1    0    0   melody                         4521
   2  PLAY   2    0    0   bass                           2310
   3  MUTE   3    0    0   ...
 ...
 F1:PLAY  F2:STOP  F3:EDIT  F4:TRKSET  F5:LOAD  F6:SAVE  F7:CONF  F10:EXIT
```
- カーソルはトラック行単位。EnterまたはF3で編集画面へ。
- 再生中は MEAS 表示が追随し、再生行を反転表示する。

### 3.2 TRACK SETTING画面
- 選択トラックの MIDI ch、ST+、キーシフト、モード、メモを数値／文字列で直接編集。
- 変更は即座に内部データへ反映し、未保存マークをタイトルに付ける。

### 3.3 編集画面（ST/GT編集＋グラフィカル表示）★本作の核
編集画面は「グラフィカル表示」と「数値イベントリスト」の連動で構成する。
カーソルを動かすと両方が同期してハイライトされる。

グラフィカル表示のモック（1小節分、縦＝音高、横＝時間、バー長＝GT）：
```
 TRK 1 [melody]  CH 1                       MEAS 003/128   TB:48
 G4 |                        ██████
 F4 |
 E4 |        ████                    ████
 D4 |
 C4 |██████        ██████
    +------|------|------|------|   (1拍ごとに縦罫、TB:48)
  NO.  NOTE   ST   GT  VEL
    1  C4     0    44   100
    2  E4    48    44   100
    3  G4    96    90    96
    4  [PROGRAM 25]
 F1:INS  F2:DEL  F3:COPY  F4:PASTE  F5:MEAS+  F6:MEAS-  F10:BACK
```
- 描画は端末文字（ブロック文字等）で行う。音高方向は表示レンジをスクロール可能にする。
- 行＝イベント。ノート行は 音名・ST・GT・VEL の4値が全て数値編集対象。
  数値を変えるとバーの位置・長さが即座に追随する（逆も同じ： バー選択中は数値が読める）。
- 入力確定は Enter、取消は Esc。数値はテンキー入力を主とする。
- 小節移動は PageUp/PageDown または小節番号の直接指定。
- 決定（2026-12-08）： グラフィカル表示はまずピアノロール型（1小節、音高×時間）を本線とする。
  五線譜表示は後段フェーズ送り（§3.4）。

### 3.4 五線譜表示の実現可能性（2026-12-08 検証メモ）
- 端末ブラille文字（2×4ドット/セル）で五線＋符頭＋符尾を描く試作を行い、
  heaven.mid の実データ2小節で描画自体は可能と確認（poc_braille_staff.py）。
- ただし「読める譜面」にする難所は描画ではなく譜面化ルール側にある：
  (1) 調号と臨時記号による音名の綴りの決定、(2) 拍をまたぐ音のタイ分割と休符の刻み、
  (3) 連桁と声部分離、(4) 端末解像度（80×25では五線1段＋リストで1〜2小節が限度）。
- 方針案： 五線譜は「表示専用・単一トラック・量子化済み」を条件に後段フェーズで扱い、
  編集は数値リストのままにする。バー型グラフィカル表示（§3.3）を本線とする案を §10 で判断。

## 4. 操作仕様（キー割り当ての原則）
- マウスは使わない。全操作がキーボードで完結する。
- ファンクションキーは画面下部に常時表示し、画面ごとに意味を変える（本家方式）。
- 数値フィールドでは数字キー入力→Enter確定。左右キーでフィールド移動、上下キーで行移動。

### 4.1 本家系のキー割当（2026-12-08 調査、STed2早見表より）
レコンポーザーの操作体系を継ぐ STed2（X68000→UNIX移植）の実績：
- 演奏系は専用キー XF1〜XF5： **XF1=PLAY（メジャープレイ）、XF2=ポイントプレイ、
  XF3=再開、XF4=一時停止、XF5=停止**。
- 編集画面内では **M=メジャープレイ、P=ポイントプレイ（全トラック）、N=ノートプレイ**。
- 小節移動： Ctrl+N＝次小節、Ctrl+B＝前小節、Tab＝小節番号指定。
- 数値編集： 0-9で直接入力、+/-で±1、Shift+>／<で±10、A-Gでノート文字入力、Returnでノート挿入。
- 編集系ファンクション： F6=範囲開始、F7=削除、F8=複写、F9=貼付、F10=行二重化。
- 備考： STed2 には Ctrl+G のグラフィック表示（譜面ビュー）があったが、
  編集画面と一体のピアノロールではなく別ビューだった。本作の §3.3 はそこが差別化点。
- 本作への適用案： F1〜F5 を XF1〜XF5 に対応させ（PLAY／POINT／RESUME／PAUSE／STOP）、
  編集画面では M／P／N を併用する。最終決定は §10-4。

## 5. 内部データモデル
- 内部表現は **RCPのイベント列そのもの**（小節＋4バイトイベント列）を正とする。
  SMF読み込み時は絶対tick列→小節/ST/GT列へ変換して取り込む。
  - 理由： 編集の基本単位が「小節内の ST/GT」であり、絶対tickで保持すると
    小節編集（挿入・削除・SameMeas）のたびに再計算が要る。
- 再生時はイベント列を走査して絶対tickへ展開する（SameMeas・ループもここで展開）。
- テンポはヘッダの初期テンポ＋TEMPO（相対変化）イベントで構成するテンポマップで管理。

## 6. 再生仕様
- 音源の既定は【決定 2026-12-08】**FluidSynth 内蔵**（SoundFontを指定して内蔵再生する）。
  外部MIDI機器への出力も ALSA 仮想ポート経由で選べるようにするが、既定にはしない。
- 出力は ALSA シーケンサ（仮想ポートを開き、FluidSynth／外部音源へ接続可能にする）。
- 再生位置は小節単位で表示。ループ指定（LoopStart/End）があれば従う。
- 制御ファイル（.cm6/.gsd）が参照されている場合、再生開始時にそのSysExを先行送信する
  （rcm2smf の ctrl 変換と等価の内容）。
- スケジューリング精度： 1tick単位の先読みキュー方式（詳細は実装設計で詰める）。

## 7. ファイル入出力
- 読込： RCP（.rcp）、R36、G36、SMF（.mid）
- 書出： SMF（必須）、RCP（§10で要否を決定）
- 制御ファイルは入力ファイルと同ディレクトリから、ヘッダ記載名（大文字小文字を厳密に）で探す。
  見つからない場合は警告を表示して制御データなしで続行する。

## 8. 実装方針
- 言語： 【決定 2026-12-08】**Python で試作を先行**する（curses＋mido を想定）。
  操作感と画面設計の検証を優先し、本実装への移植は試作の評価後に判断する。
  ただし形式層・モデル層は UI から分離し、移植時にそのまま持っていける形にする。
- 構成： 形式層（RCP/SMF読み書き）／モデル層（小節・イベント列）／再生層（ALSA出力）／
  UI層（TUI 3画面）の4層に分け、形式層とモデル層はUIなしで単体テスト可能にする。
- テストデータ： SMU-log復元の実RCP 15件＋変換済みSMFを回帰用に固定する。
- フェーズ定義（2026-12-08 決定）：
  - **Phase 1（試作）**： RCP/SMF読み込み、トラック画面、編集画面の表示
    （ピアノロール＋数値リスト、編集操作はしない）、ALSA経由の再生。
    合格条件は §9 の 1・2・4・5（3の編集往復は Phase 2 へ移す）。
  - **Phase 2**： ST/GT編集、TRACK SETTING の変更、SMF書出（合格条件3）。
  - **Phase 3以降**： RCP書出の要否判断、リズムトラック、五線譜表示の検証。

## 9. 合格条件（先行固定）
1. 復元RCP 15件が全て読み込め、トラック画面の表示値（トラック数・ch・ST+・メモ・
   小節数）が rcm2smf の変換結果と一致する。
2. 再生時、各ファイルの総tick数とノートオン件数が、変換済みSMFの集計値と一致する
   （SUMMERT は元データ破損のため対象外とすることを明記）。
3. 編集でノートを1件追加・変更・削除し、SMFへ書き出した結果を再読み込みして
   意図した差分だけが現れる（往復テスト）。
4. 全操作がキーボードのみで完結し、80×25端末で表示が崩れない。
5. 異常系： 制御ファイル欠落、破損RCP（SUMMERT）でも異常終了せず、理由を表示する。

## 10. 未決事項（天知の判断待ち）
0. グラフィカル表示の形態： 【決定 2026-12-08】まずピアノロール型で組む。五線譜は後段。
1. 実装言語： 【決定 2026-12-08】Python で試作先行。
2. Phase 1の範囲： 【決定 2026-12-08】読み込み＋表示＋再生まで。編集は Phase 2。
3. 書出形式： 【決定 2026-12-08】Phase 2 は SMF のみとする。RCP書出の要否は
   Phase 3 以降に再判断する（§11.1）。
4. 再生キー割当： 【決定 2026-12-08】XF式を採用（F1〜F5＝PLAY／POINT／RESUME／PAUSE／STOP、
   編集画面では M／P／N 併用。§4.1）
5. リズムトラック： 初期範囲に入れるか、後回しか → Phase 3 で判断（保留）
6. 音源の既定： 【決定 2026-12-08】FluidSynth内蔵を既定にする。

## 11. Phase 2 実装仕様（2026-12-08 実装）

### 11.1 範囲の決定
- 書出は **SMF のみ**（天知の決定、2026-12-08）。RCP 書出は後段フェーズで再判断する。
- 編集は内部モデル（トラックの小節＝抽出済みイベント列）に対して行い、
  編集のたびに小節列から抽出済みイベント列を再構築して再生・書出へ反映する。
- **VEL=0 のダミーノートも通常の編集・削除対象**とする（Phase 1 では表示のみだった）。

### 11.2 編集画面のキーとフィールド規則
- フィールドカーソル（NOTE／ST／GT／VEL）を左右キーで移動する。上下キーで
  イベントを移動し、フィールドが移動先イベントに無い場合は先頭の有効フィールドへ落ちる。
- 数字キーで数値を入力し Enter で確定、Esc で取消。矢印キーは確定してから移動する。
  +/- は現在フィールドを ±1 して即確定する。
- フィールドの意味はイベント種別で変わる：
  - ノート： NOTE＝音名（0–127）、ST／GT＝0–上限（RCP は 0xFF、G36 は 0xFFFF）、VEL＝0–127
  - PROGRAM： GT＝プログラム番号（0–127）と ST
  - CONTROL： GT＝CC 番号、VEL＝値（各 0–127）と ST
  - PITCH： GT＝14 ビットベンド値（0–16383、GT／VEL バイトに分割格納）と ST
  - その他： ST のみ。MusicKey／Comment は編集対象外。
- NOTE フィールドが有効な間は A–G キーが音名入力になる（オクターブ維持、# で半音上げ）。
  この文脈でのみ G キーは GM-MAP 切替より音名入力が優先される。
- NOTE フィールドでの数字キーは生のノート番号ではなくオクターブ番号として即時確定する
  （C の後に 4 で C4。レコンポーザ式）。ST／GT／VEL の数字入力は従来どおりバッファ＋Enter 確定。
- 特殊イベントからノートイベントへカーソルを移動した時は、フィールドが自動で NOTE に戻る
  （音名入力がそのまま使えるようにするため）。
- Enter（入力バッファが空）でカーソル直後にノートを挿入（ST=0 で後続のタイミングを
  変えない、GT=1 拍、VEL=100）。Delete／Backspace／X でイベントを削除する。

### 11.3 挿入・削除の意味論
- 削除は後続イベントのタイミングを保存する：
  1. 直前イベントが自らの ST を全て消費し、削除分の ST を上限内に吸収できる場合は
     直前イベントの ST に合算して削除する。
  2. 小節の唯一のイベントであれば単に取り除く。
  3. それ以外は同じ ST を持つ VEL=0 ダミーノートに置き換える（GT は元のノートから引き継ぐ）。

### 11.4 トラック画面の設定キー
- C＝MIDI チャンネル（0 で OFF、1–16）、K＝キーシフト（−63..63、負数は +0x80 した
  生バイトで格納）、S＝ST+（−480..480）、E＝メモ（印字可能 ASCII、最大 36 バイト、
  cp932 で格納）、T＝ミュート切替、O＝プログラム上書き（Phase 1 から継続）。
- チャンネル／キー／ST+／ミュートの変更は再生エンジンの再展開を伴い、
  いずれの変更も未保存マーク（タイトル横の `*`）を立てる。

### 11.5 SMF 書出（W キー）
- 保存先は入力ファイルと同ディレクトリで、ファイル名は元の stem ＋ `.mid`。
  入力が .mid／.smf の場合は stem ＋ `_edited.mid` とする。
- 形式は Format 1。コンダクタートラックにタイトル・拍子・テンポマップと
  制御ファイル SysEx を置き、ミュート中のトラックも含めイベントを持つ
  （またはメモのある）全トラックを書き出す。

## 12. リズムトラック検討（2026-12-08、検討のみ・未実装）

調査結果：RCP 形式に独立したリズムトラックのデータ構造は存在しない。

- ドラムは通常トラック（多くは CH10）として記録され、現行実装で再生・表示・編集とも処理できている（HEAVEN の TRK10 "Drums" 等）。
- 「リズムトラック」と呼ばれるものは次の別物である。
  1. MCP 形式のパターン＋シーケンス方式（rcm2smf の extractRhythm）。旧形式専用で、復元コーパス（RCP 15曲）に MCP は無い。
  2. RCP ヘッダのリズムアサイン表（32件：名前→ノート番号）。レコンポーザ編集画面でドラム名を表示するための表で、再生変換には使われない（rcm2smf も未使用）。全曲に MT-32 標準キットの表が入っている（cho2_tra は SC 用の16件）。
  3. CM6 内の MT-32 リズムセットアップ（キー割当・レベル・パン）。GM-MAP では他の MT-32 SysEx と一緒に捨てているが、MT-32 リズムキーは GM ドラムとほぼ一致するよう設計されており実害は小さい。
  4. トラックタイプ 0x80 の痕跡：初期データ init.rcp では TRK10 が CH10＋0x80 で置かれるが、実曲では立っていないことが多く、リズムトラックの判定には使えない。
- 残る実質的な課題は表示・編集の分かりにくさのみ：ドラムトラックのノートが音名（C1 等）で表示され、何の打楽器か分からない。
- 選択肢：A（推奨）編集画面でドラム CH のトラックは音名の代わりにアサイン名を表示（GM-MAP 時は GM ドラム名）。B MCP サポート（コーパスに無いため不要）。C GM-MAP でのリズムキー厳密変換（標準キットではほぼ恒等、効果僅少）。D 専用リズム編集グリッド（ピアノロールで代替可、優先度低）。
- 特記：touku.rcp のドラムトラックにはノート 0〜34（MT-32 リズム範囲外）が混在する。データ側の癖として記録。

## 13. Phase 3a リズムマップ表示（2026-12-08 実装）

- 天知の決定：マトリックス形式のリズムマップを、まず表示のみで導入する（編集は次段 3b）。
- 編集画面でドラム CH（CH10）のトラックは自動でマトリックス表示になる。R キーでピアノロールと切替（手動指定はトラック切替でリセット）。
- 行＝楽器（その小節で使われているものだけ、音高の降順）、列＝16 分ステップ。名前は曲のアサイン表（GM-MAP 時は GM ドラム名）。
- セル：ベロシティ3段階（○◎●）。同一セルの複数ヒットは +、グリッド外のヒットは ~（両方は *）で示す。タイトル行に off-grid 件数を表示。
- データは一切動かさない（表示だけの近似）。グリッドに収まらない小節や幅を超える場合はピアノロールへ自動フォールバック。
- 検証：HEAVEN ドラム全 1083 ヒット保存・off-grid 14 件一致、pty 実駆動で表示と R 切替を確認。

## 14. Phase 3b リズムマップ編集（2026-12-09 確定）

ドラフト PHASE3B_DRAFT.md を基に、天知が推奨案を一括承認して確定した。
§13 のマトリックス表示にセル単位の編集を足す。

### 操作

- マトリックス表示中は矢印キーがセルカーソル（行＝楽器、列＝ステップ）を動かす。
  セルカーソルと数値リストの event_idx は一本化する：ヒットのあるセルでは
  そのイベント、空セルでは「その tick 以前の最後のイベント」（挿入アンカー）を指す。
- Space：トグル（空セル→ヒット追加、ヒット有り→削除）。Enter もマトリックス
  モード内ではトグルに寄せる（リストモードの Enter＝挿入は不変）。
- ＋／−：ベロシティの帯を 1 段移動。数字 1/2/3 で直接指定。
  実値は弱＝40／中＝80／強＝110（表示帯は 3a の ○＜50／◎50–89／●≧90）。
- X／Del：セルのヒットを削除（トグル OFF と同じ）。
- 行（楽器）はトラック全体で使われる楽器集合（音高降順、カーソル中心に窓表示）。
  新規楽器の導入は 3b の対象外（数値リスト側で可能）。

### データ規則

- 追加は model.insert_note_at による ST 分割：挿入位置の直前イベントの ST を
  「セルまでの距離＋残り」に割る（同一 tick への追加＝和音もこの特殊ケース）。
  追加ヒットの GT はアサイン表の gate_time、無ければステップ長。
- 削除は Phase 2 の delete_event（ST 吸収／ダミー置換）をそのまま使う。
  複数ヒット（+）セルのトグル OFF は全ヒット削除。
- 小節の総 ST は編集で不変（2026-12-09 追加、天知の指摘で確定）：最後の
  NOTE の後ろには割るべき休符が無いので、小節末尾以降への挿入は拒否する
  （伸ばしたい場合はリスト側で末尾イベントの ST を編集する）。マトリックスの
  列数は公称小節長ではなく小節のデータ長で決まる。単独イベントの削除も
  小節長を潰さず、ダミー置換で長さを保存する。
- off-grid（~）のヒットを含むセルはマトリックスでは編集不可（読み取り専用）。
  位置を動かさない原則（§13）を編集でも守る。数値リスト側では編集可。

### ST 合計の表示（2026-12-09 追加、RCM98 の仕様）

小節の ST 合計を、編集画面ヘッダ（ΣST:合計、公称小節長と違う場合は
ΣST:合計/公称）と、イベントリストの末尾（TOTAL 行）に表示する。
小節の tick が合っているかをその場で確認できるようにするため。

### 無音セル（2026-12-09 追加、天知の指摘で確定）

鳴らないイベントの表記が ST スキップと VEL=0 で混在する問題への扱い。
「鳴る」の定義は展開規則に一致させる：GT＞0 かつ VEL＞0 のときだけ鳴る。
それ以外のノートイベント（VEL=0、または GT=0 の休符イベント）は無音セル。

- 表示：無音セルに × マーク（薄く）。空セル（·）と区別する。
- Space（無音セル）：新規挿入せず、そのイベントを復活させる
  （VEL＝80、GT=0 なら GT もアサイン gate_time／ステップ長に修復）。
- ＋／−・1-3（無音セル）：帯のベロシティで復活（無音は最弱帯の下）。
- X／Del（無音セル）：無音イベントを削除して空セルにする。
- off-grid の無音イベントを含むセルも読み取り専用（従来規則の拡張）。

### 合格条件

- 3b-1：空セル ON → SMF 書き出し差分がその 1 音の追加だけ。
- 3b-2：ヒット OFF → 差分がその 1 音の削除だけ（前後のタイミング不変）。
- 3b-3：ベロシティ変更 → 差分がその音のベロシティだけ。
- 3b-4：HEAVEN の off-grid 14 件は、任意のマトリックス編集＋書き出し後も不変。
- 3b-5：回帰 — 既存テスト全件パス、47 曲コーパスの読み込み全件成功。
- 3b-6：無音セルの復活 → 差分がその 1 音の出現だけ。無音イベントの削除 →
  音数・総 tick 不変。GT=0／VEL＞0 のイベントはヒットでなく無音に分類。
- 3b-7：小節の総 ST は編集不変 — 末尾以降への挿入は拒否され、小節の
  データ長で列数が決まる（96 tick の小節は 8 列）。単独イベント削除後も
  小節長は保存される。

## 15. Phase 4 コントローラレーン＋リスト表示改善（2026-12-09 確定）

五線譜表示は見送り（天知の判断）。代わりに、数値リストでは形が見えない
演奏情報（ベロシティ／PITCH／EXPRESSION／VOLUME 等）の表示を固める。

### コントローラレーン

- V キーでレーン表示を巡回：OFF → VEL → PITCH → EXPRESSION → VOLUME →
  PAN → MODULATION → OFF（そのトラックに存在するパラメータだけ）。
  レーンはピアノロール／マトリックスの領域に描き、表示中はレーン優先。
  R（マトリックス）・トラック切替・編集画面入り直しでレーンは解除。
- VEL：ノート開始位置の列に、その列の最大ベロシティの棒。
- CC：階段関数（値は次のイベントまで持続し、前の小節から引き継ぐ）。
- PITCH：センター線＋上下。単位は半音換算、レンジは後述の決定規則。
- カーソルイベントの列は反転表示で示す。データは動かさない（表示のみ）。

### リスト表示改善

- CONTROL の INFO は CC 名で表示（CC#11=96 → EXPRESSION 96）。
- PITCH の INFO は半音換算（BEND +1.50）。ベンドレンジの決定規則：
  トラック内の RPN ベンドセンシティビティ > 曲の MT-32 パッチバンク値
  > GM 既定 2。RPN 選択中に NRPN 選択や RPN NULL が来たら解除扱い。
- RPN/NRPN シーケンスは開始イベントの INFO に意味表示
  （RPN BEND RANGE 12 等）。

### 合格条件

- 4-1：レーンの系列抽出がデータと一致（EXP の引き継ぎ、ベンドの振れ幅と
  センター復帰、VEL の最大値）。
- 4-2：CC 名表示と半音換算が正しい（8192 @ ±12 = +12.00）。
- 4-3：コーパス内の RPN ベンドレンジが解析でき、隣接シーケンスには
  ラベルが付く。
- 4-4：回帰 — 既存テスト全件パス。

## 16. ワイドビュー（2026-12-09 追加）

グラフィック表示を別ウインドウに分ける案は採らない（天知の判断：
統合型のまま）。代わりに編集画面にワイドビューを追加する。

- Z キーで切替。リストはヘッダ＋カーソル行の2行に縮み、ロール／
  マトリックス／レーンが空いた高さを使う。数値リストとの連動という
  本作の核は、カーソル行が常時見えることで保たれる。
- 編集操作は通常時と同一（ワイドは表示モードであって編集モードでは
  ない）。トラック切替・編集画面入り直しで解除。
- 合格条件：通常時とワイド時で描画座標が変わること（軸とリストヘッダ
  の行位置で検証）、回帰全PASS。

## 17. GSサポート：GS-MAP（2026-12-09 確定）

GSDファイルを使う楽曲を再生できるレベルに持っていくことを主目標と
する（天知の指定）。調査で判明した欠陥：GS曲にもMT-32変換（プログ
ラム変換＋パン反転）がかかっていた／音色がGSD側にしかない曲は全
パート初期音色で鳴っていた／素のSMFもMT-32変換されていた。

### 設計

- 曲種判定（mt32gm.song_kind）：CM6あり→mt32、GSD/GSD2またはGS
  SysExあり→gs、それ以外→plain。CM6とGSDの両方がある曲
  （VENUS-CM）はMT-32編曲として mt32 扱い。
- 変換は曲種別：mt32 は従来どおり。gs はプログラム素通し・パン
  反転なし・バンクセレクト（CC0/CC32）除去・GS SysExを送らず
  GMリセット・セットアップ小節スキップ。plain は無変換。
- GSDパート音色の注入：GSDのパートブロック（0x7Aバイト×16、
  オフセット1＝トーン番号）を format_rcp.parse_gsd_part_tones で
  {チャンネル: トーン} 化し、再生開始時に初期プログラムとして
  送る。パート番号→チャンネルの対応はGSアドレス規約（n=0が
  CH10、n=1..9がCH1..9、n=10..15がCH11..16）。トラック内の
  プログラム・チェンジが後から来ればそちらが勝ち、音色上書き
  （Oキー）も注入に効く。
- 外部ポート（実SC-88）では従来どおり無変換でGSD SysExごと送る。
- ヘッダ表示は曲種で GM-MAP / GS-MAP を出し分ける。

### 合格条件

- GS-1：GSDトーンが全チャンネル注入され、SysExはGMリセットのみ。
- GS-2：トラック内プログラムは素通し（変換・改変なし）、バンク
  セレクトは送られない。
- GS-3：素のSMFのプログラムが無変換。
- GS-4：回帰 — MT-32のGM-MAP含め既存テスト全PASS。
- 検査フィクスチャは GRAD94（VENUS-GS は 2026-12-09 に天知が
  検査対象から除外）。

### 17.1 追補：GS曲のベンド・レンジ（2026-12-09）

GS曲にはRPNベンド・レンジが一切なく、FluidSynthの既定±2のままに
なっていた。正体はGSDパート・パッチ内のBENDコントローラ・ブロッ
ク（パートブロック内オフセット0x42、先頭バイト＝64＋半音数。
rcm2smfの initialGsPartBytes テーブルで裏取り）。GRAD94は全パー
ト+12、HAPPYはパートごとに+12/+2混在。GS-MAPの事前送信でGMリ
セット後にRPNベンド・センシティビティとして送る（ドラムCH除
く）。レーン／リストのベンド半音換算も同じ値を参照する
（lane.track_bend_range：RPN＞GSD＞CM6＞2）。

## 18. Phase 5 作曲・編集の必須基盤（2026-12-26 実装）

ゼロから1曲を打ち込み SMF として保存・再読込できる必須基盤を4サブステップで実装した。

### 18.1 新規作成・曲ヘッダ設定・ファイル入出力（5a）
- `main.py` の引数なし起動（または `--new`）およびトラック画面 `N` キーで、
  `model.new_song()`（18Trk・CH1..16+OFF×2・TB=48・TEMPO=120・4/4・初期1小節）を生成。
- トラック画面 `H`（CONF サブメニュー）：`1:TITLE / 2:TEMPO / 3:BEAT / 4:KEY / 5:TB / 6:BIAS`
  をインライン編集（`model.parse_key_name` で調号往復対応）。
- トラック画面 `L`（Load）・`F6`（Save As）・`W`（SMF書出、保存成功で `dirty=False`）。
  未保存変更（`dirty=True`）がある場合の `Q`/`F10`/`L`/`N` には確認プロンプト（`y/N`）を挟む。

### 18.2 小節操作・小節ジャンプ（5b）
- 編集画面 `:`（MEAS OP サブメニュー）：`i` 後ろへ挿入 / `I` 前へ挿入 / `d` 削除（最低1小節維持） /
  `c` クリア / `y` 小節コピー / `p` 小節ペースト（`model.insert_measure` 他）。
- 編集画面 `J`：1-based 小節番号指定で即座にジャンプ。

### 18.3 特殊イベント挿入・フィールド編集拡張（5c）
- 編集画面 `I`（INS EVT サブメニュー）：`p:PROGRAM / c:CONTROL / b:PITCH / t:TEMPO / k:BANK_PRG / l:BANK_PRG_L / m:MIDI_CH / a:AFTER_C / K:AFTER_K / M:MUSIC_KEY / /:COMMENT` を挿入（`model.SPECIAL_EVENT_SPECS` / `insert_event_after`）。
- `model.event_fields` / `set_event_field` を拡張し、`TEMPO`・`BANK_PRG(_L)`・`MIDI_CH`・`AFTER_C`・`AFTER_K`
  の直接数値編集と、リスト `INFO` 列の意味表示に対応。

### 18.4 範囲編集 & Undo / Redo（5d）
- 編集画面 `F6` 範囲選択アンカートグル（選択行をハイライト）、`F7` カット（タイミング保持削除 `delete_range`）、
  `F8` コピー、`F9` ペースト、`Ctrl+D` 行二重化（`duplicate_event`）。
- `model.UndoStack`（最大100段の軽量曲スナップショット）を導入し、`U`（Undo）/ `Ctrl+R`（Redo）で
  イベント・小節・マトリックス・トラック設定・曲ヘッダ変更を一貫して取り消し・やり直し可能。
- 検証：`tests/check_phase5.py`（5a〜5d 単体＋80×25 TUI E2E）全PASS、`tests/refs_corpus2/` 28曲回帰 DIFF=0。

## 19. Phase 6 高速ステップ入力・一括変換・トラック管理（2026-12-26 実装）

### 19.1 ステップ入力の効率化（6a）
- 編集画面 `/`（STEP PRESET サブメニュー）：`time_base` に応じた全音符〜32分・付点・3連符（`1/1`〜`1/16T`）の ST/GT プリセット選択（`0` で直前値引き継ぎに戻す、`model.note_step_presets`）。設定中はヘッダに `STEP:1/8` 等を表示。
- `Enter`（空バッファ）：プリセット指定があればその ST/GT、無ければ直前ノートの ST/GT/VEL を引き継いで挿入（`model.insert_step_note`）。
- `Space`（リストモード）：`ST=0` の和音ノート挿入（直前ノートまたはプリセットの GT/VEL を継承）。
- `.`（リストモード）：現在プリセット長（未設定時は1拍）の休符挿入（直前イベントの ST 拡張、不可または空小節時は VEL=0 休符挿入、`model.insert_rest`）。
- `<` / `>`：現在フィールドを `±10`（`NOTE` フィールド上は `±12` オクターブ上下）。
- `Ctrl+A`：入力時自動試聴（`AUD` 表示）のトグル。

### 19.2 一括変換（6b）
- 編集画面 `T`（XFORM サブメニュー）：範囲選択中（`F6`）なら選択範囲、未選択なら現在小節全体へ一括適用（すべて Undo 対応）。
  - `t` トランスポーズ（`-48..48` 半音、`model.transform_transpose`）
  - `v` ベロシティ増減（`-127..127`、発音ノートのみ、`model.transform_velocity_offset`）
  - `r` ベロシティランプ（`start-end` 直線補間、`model.transform_velocity_ramp`）
  - `g` ゲートタイム率変更（`1..400%`、`model.transform_gate_ratio`）
  - `q` クオンタイズ（指定グリッドへ吸着し小節総 ST を厳密保存、`model.transform_quantize`）

### 19.3 トラック管理強化（6c）
- トラック画面 `Space`：`SOLO` トグル（`Track.solo`、表示 `SOLO`/`S-MT`）。`model.expand_song()` は1トラック以上 SOLO が立っていれば SOLO かつ非ミュートのトラックのみ展開（`include_muted=True` の SMF 書出は全トラック保持）。
- トラック画面 `D`（TRK OP サブメニュー）：`y` コピー / `p` ペースト / `c` クリア / `s` 下とスワップ / `S` 上とスワップ / `m` クリップボードを小節単位で時系列マージ（`model.merge_tracks`）。
- 検証：`tests/check_phase6.py`（6a〜6c 単体＋80×25 TUI E2E）および `tests/check_phase5.py` 全PASS。

## 20. Phase 7 再生体験の強化・既存ギャップ解消（2026-12-26 実装）

### 20.1 再生エンジンの強化（7a / 7b）
- **リアルタイム MUTE / SOLO**：`Player` に再生用フル展開 `_play_expanded`（`include_muted=True`）と
  トラック別発音追跡 `_sounding_by_track` を追加（`player.expanded` は既存テスト互換のため維持）。
  再生中の `T`（MUTE）/ `Space`（SOLO）は `player.sync_mute_solo()` により再生を止めず即座に反映し、
  非可聴となったトラックの発音中ノートだけ Note Off する。
- **区間ループ再生（`Ctrl+L`）**：0-based 小節範囲 `Player.loop_range` を設定し、終端到達時に
  `_all_notes_off()` のうえ開始小節へ巻き戻す（ヘッダに `LOOP:a-b` 表示）。
- **メトロノーム（`Ctrl+K`）**：`Player.metronome` ON 時、各拍のタイミングで CH10 に
  Hi/Low Wood Block（note 76/77）をスケジューリング送信（ヘッダに `CLICK` 表示）。
- **MIDI 出力ポート切替（トラック画面 `F7`）**：`player.list_output_ports()` / `switch_output()` により
  ALSA 出力ポートまたは `null` バックエンドへ実行中切替可能。

### 20.2 可視化・既存ギャップ解消（7c / 7d）
- **再生位置カーソル**：再生中、ピアノロール・コントローラレーンに縦線 `│`＋軸マーカー `▲`、
  リズムマップ軸に `▲` をリアルタイム描画。
- **GS 曲ヘッダの `BEND±` 表示 & 80桁レイアウト改善**：`song_kind == "gs"` でも `gsd_part_bends` から
  `BEND±` を表示し、ポート名短縮表示により 80 桁端末で `OUT`/`STATE`/`TICK`/`MEAS`/`GS-MAP`/`BEND`/`LOOP`/`CLICK` が収まるよう調整。
- **SMF インポート時の SysEx 保持**：`format_smf.py` が SysEx を `song.ctrl_sysex["SMF"]` へ保持し、
  GS SysEx を含む SMF の `song_kind == "gs"` 判定を有効化。
- **リズムマップの新規ドラム追加（`A`）**：リストへ戻らずノート番号（0–127）を指定して新規楽器行を追加可能。
- 検証：`tests/check_phase7.py`（7a〜7c 単体＋GRAD94 での 80×25 TUI E2E）および Phase 5/6 全PASS。

## 21. Phase 8 RCP/G36 書き出し・構造イベント保持・テーブル編集（2026-12-26 実装）

### 21.1 RCP / G36 バイナリ書き出し（8a）
- `rcm98/format_rcp_export.py` を新設し、`export_rcp()`（4バイトイベント・18/36トラック）および
  `export_g36()`（6バイトイベント・16bit ST/GT）を実装。
- ヘッダ、メモ12行、制御ファイル名、リズムアサイン（32/128件）、ユーザーSysEx（8件）、
  トラックヘッダ、長尺イベント（`TrExcl`/`ExtCmd`/`Comment` の `0xF7` 分割）、`SameMeas` オフセット、
  `LoopStart`/`LoopEnd` を `format_rcp.py` と対称にエンコードする。
- トラック画面 `F6`（Save As）は拡張子（`.rcp`/`.r36`、`.g36`、その他は `.mid`）で書出形式を自動判別。

### 21.2 構造イベント保持・編集（8b）
- `track.measures` 内に `SAME_MEAS`・`LOOP_START`・`LOOP_END` を構造のまま保持し、`model.rebuild_extracted()`
  が構造イベントを含む場合のみ自動展開（`_expand_structured_measures`）することで、再生・SMF書出の展開と
  RCP/G36 の構造保存を両立。
- 編集画面 `:`（MEAS OP）に `s:SAME`（指定小節への SameMeas 参照化）・`x:EXP`（SameMeas 実体展開）、
  `I`（INS EVT）に `[:LoopStart`・`]:LoopEnd` を追加。

### 21.3 RCM 固有テーブル編集 UI（8c）
- トラック画面 `F8`（RCM TABLES サブメニュー）：`1` リズムアサイン（#1–32、`idx,name,note,gate`）および
  `2` ユーザーエクスクルーシブ（#0–7、`idx,memo|hex`）の編集プロンプトを追加（`UndoStack` 対応）。
- 検証：`tests/check_phase8.py`（8a/8b 単体、既存 `tests/refs_corpus2/` 34曲の非破壊一時ディレクトリ往復
  34/34 完全一致、80×25 TUI E2E）全PASS。

## 22. GemJam Music Skills 導入・音楽理論コア統合（2026-12-26）

- `googlecreativelab/agent-skills`（Apache 2.0）の `gemjam/skills/` 8スキルを
  `.agents/skills/` に配置。
- `symbolic-midi-and-theory` のアルゴリズムを `rcm98/theory.py` へ移植：
  - 文脈に応じた異名同音スペリング（`spell_pitch` / `pitch_label`、`B#3`/`Cb4`/`F##4` 境界オクターブ対応）
  - 異名同音パース（`note_name_to_midi`）
  - Krumhansl-Schmuckler 調性検出（`detect_key` / `detect_song_key`、ドラム CH10・無音除外）
  - LLM 向けコンパクト記号表現（`format_measure_compact`）
- `rcm98/app.py` へ統合：
  - 編集画面リスト・ピアノロール縦軸・試聴メッセージ・POLY aftertouch 表示を曲の調号（`key_name(song.key)`）に連動。
  - トラック画面 `H`（CONF）に `7:AUTO-KEY` を追加（Undo 対応、相関係数 `r` 表示）。
- 検証：`tests/check_theory.py`（境界異名同音・GRAD94 調性検出 `F, r=0.91`・コンパクト表現・80×25 TUI E2E）および `tests/check_phase8.py` 全PASS。

## 23. AI アシスト（Gemini 伴奏生成・リハーモナイズ）（2026-12-26 実装）

- `.agents/skills/llm-symbolic-music-generation` と最新 `google-genai`
  Interactions API（`gemini-helium` 既定、`RCM98_GEMINI_MODEL` で上書き可）を使用。
- `rcm98/ai_assist.py`：
  - `build_context_prompt()`：`theory.format_measure_compact()` を用いて対象小節範囲＋参照トラック＋調号（自動検出併記）を圧縮直列化。
  - `generate_with_gemini()`：`response_format={"type": "text", "mime_type": "application/json", "schema": REVISION_SCHEMA}`, `store=False` で構造化出力を取得（遅延 import・`GEMINI_API_KEY` 未設定時は安全にエラー案内）。
  - `validate_revision()` / `notes_to_rcm_measure()`：範囲外ノート除去、和音 `ST=0` 処理、公称小節長 `ΣST` 厳密一致。
  - `save_prompt()`：API キー不要のオフラインプロンプト出力。
- `rcm98/app.py`：
  - 全画面共通 `Ctrl+E`：`1:ACCOMP / 2:REHARM / 3:CONTINUE / 4:CUSTOM / 5:EXPORT-PROMPT`。
  - バックグラウンドスレッド実行＋完了後プレビュー画面（`Enter` 空きトラック適用 / `O` 上書き（Undo可）/ `Esc` 破棄）。
- 検証：`tests/check_ai_assist.py`（プロンプト・変換・モック Interactions API・キー未設定ガード・80×25 TUI オフライン出力）全PASS。

### 23.1 エージェント駆動バックエンド（方式 A＋B、2026-12-26 追補）
API キー／無料枠を使わず運用できるよう、2 つの方式を追加した。
- **方式 A（ファイル往復）**：`Ctrl+E` → `5:EXP-PRM`（`rcm98_ai_prompt.txt` 出力）→
  任意のエージェントが `rcm98_ai_result.json` を作成 → `Ctrl+E` → `6:IMP-JSON`
  で読み込みプレビュー・適用（`parse_revision_text` がコードフェンスや前後の説明文を許容）。
- **方式 B（外部 CLI 直接呼出）**：環境変数 `RCM98_AI_CMD`（例：`claude -p`、
  `ollama run gemma4:e4b`）を設定すると、`generate_revision()` が Gemini API の代わりに
  そのコマンドへプロンプトを stdin 送信し stdout JSON をストリーム受信（キャンセル時は
  サブプロセスを `terminate()`、`RCM98_AI_CMD` ＞ `GEMINI_API_KEY` の優先順）。
- **制御イベント保持**：`apply_revision()` は上書き時に元小節の非ノートイベント
  （`PROGRAM`/`CONTROL`/`PITCH`/`TEMPO`/`BANK_PRG`/`SysEx` 等）を元 tick 位置に保持し、
  空きトラックへの新規コピー時は元トラックの MIDI ch・初期音色/CC をクローンする。

## 24. フルコントロール MCP サーバー＆ TUI ライブ IPC 連携（2026-12-27 実装）

AI エージェントから曲作成・編集・理論解析・再生試聴・保存までを完全操作できるよう、
`curses` 非依存の共通コントローラ層と MCP サーバー（公式 Python `mcp` SDK 2.x / `MCPServer`）を追加した。

### 24.1 アーキテクチャ（2 モード共通仕様）
- **`rcm98/controller.py`（`SessionController`）**：全 20 ツール＋3 リソースの実体。
  外部境界は **1-based**（`track`, `meas`）、`event_idx`/`after_idx`/`start_idx`/`end_idx` は **0-based**（`after_idx=-1` で小節先頭挿入）。全変更操作が `UndoStack`・`player.refresh()`・`dirty` を一貫管理する。
- **`rcm98/mcp_server.py` / `scripts/rcm98_mcp.py`**：stdio JSON-RPC MCP サーバー。
  - **Mode A（ヘッドレス単独）**：`SessionController` を内蔵し、起動時は軽量 `NullBackend`、初回再生・試聴・ポート指定時に遅延オーディオ初期化（`--audio=auto|fluidsynth|midi|null`）。`stdout` は MCP プロトコル専用とし、起動ログは `stderr` へ逃がす。
  - **Mode B（TUI ライブ連携）**：`--ipc <socket>` または `RCM98_IPC_SOCKET` 指定時、全呼び出しを `IpcClient` 経由で稼働中 TUI へ転送する。
- **`rcm98/ipc.py`（`IpcServer` / `IpcClient`）**：`AF_UNIX` `SOCK_STREAM` 上の改行区切り JSON-RPC。
  受信スレッドは `queue.Queue` に積み、`App.run()` の 50 ms ループ内 `_poll_ipc()` が curses メインスレッド上で処理・即座に再描画する（人間とエージェントが同一 `UndoStack` を共有）。
- **`main.py`**：`--mcp-ipc [socket_path]`（省略時 `/tmp/rcm98.sock`）を追加。

### 24.2 公開ツール（20）・リソース（3）
- **ソング・履歴 (6)**：`song_new`, `song_load`, `song_save`（既定 `overwrite=False` で既存ファイル保護）, `song_info`, `song_config`, `song_history`（`undo`/`redo`）
- **トラック (2)**：`track_config`（再生中ライブ MUTE/SOLO 対応）, `track_op`（`copy`/`paste`/`clear`/`swap`/`merge`）
- **小節・一括書込 (3)**：`measure_read`（`compact`/`beats`/`events`）, `measure_write_notes`（制御保持 & `ΣST` 不変）, `measure_op`（`insert_*`/`delete`/`clear`/`copy`/`paste`/`set_same`/`expand_same`）
- **精密イベント・変換 (4)**：`event_insert`（NOTE/CHORD/REST/特殊イベント全種）, `event_edit`, `event_delete`, `transform`（`transpose`/`vel_offset`/`vel_ramp`/`gate_ratio`/`quantize`）
- **リズム・RCM テーブル (2)**：`rhythm_matrix`（`read`/`edit`/`add_note`）, `rcm_table`（`rhythm_assign`/`user_sysex`）
- **再生・理論 (3)**：`player_transport`（`status`/`play`/`pause`/`resume`/`stop`/`audition_note`）, `player_config`（ループ/クリック/GM-GS/ベンド上書き/ポート切替）, `theory_analyze`（`detect_key`/`controller_lane`）
- **リソース (3)**：`rcm98://song/summary`, `rcm98://track/{track}/compact/{start}-{end}`, `rcm98://player/status`

### 24.3 検証
- `tests/check_mcp.py`：全 20 ツール＋3 リソース、`overwrite=False` 保護、`.mid`/`.rcp`/`.g36` 一時ディレクトリ往復、コーパス非破壊読込、`mcp.client.stdio` 実プロトコル往復。
- `tests/check_mcp_ipc.py`：80×25 `pty` 上で `main.py --new --mcp-ipc` を起動し、MCP stdio → IPC ライブ同期・Undo・画面表示・終了時ソケット削除を検証。

## 25. オフライン・サウンドレンダリング（2026-12-27 実装）

`rcm98/render.py` を新設し、TUI で再生した音と一致するオフラインオーディオ書き出し
（`.wav` / `.mp3` / `.flac` / `.ogg`、ステム書き出し、ピークノーマライズ）を追加した。

- **再生忠実な一時 SMF 生成（`build_render_smf`）**：`player.py` と同一ルールで変換
  （`MUTE`/`SOLO` 反映、MT-32→GM マップ＆パン反転、GS バンクセレクト除去＆GSD 初期音色注入、
  `program_overrides`、`bend_override` / CM6 / GSD / RCP-G36 既定 `±12` RPN、
  曲中 GS `40 2x 10` の RPN 変換、GM/GS/XG Reset 直後の RPN 再送、
  MT-32 セットアップ小節スキップ、末尾余韻 `tail_sec` パディング）。
- **合成・正規化・変換**：FluidSynth（`-ni -T wav -F`）で高速 WAV 合成 →
  任意で純標準ライブラリ `wave`+`array('h')` によるピークノーマライズ（既定 `-1.0 dBFS`）→
  `.mp3`（`libmp3lame`）/ `.flac` / `.ogg`（`libvorbis`）は `ffmpeg` 経由（全サブプロセス `stdout=DEVNULL`）。
- **ステム書き出し（`render_stems`）**：再生対象（非ミュート／ソロ有効）かつノートありの
  各トラックを `trk01_<memo>.<fmt>` としてディレクトリへ一括出力。
- **TUI 統合**：`F6` Save As で `.wav`/`.mp3`/`.flac`/`.ogg` を指定すると `Song` スナップショット
  をバックグラウンドスレッドで非同期レンダリング。
- **MCP 統合**：`SessionController.audio_render` / MCP ツール `audio_render`（計 21 ツール）を追加。
- **検証**：`tests/check_render.py`（RPN ベンド・ミュート忠実性、4 形式出力、上書き保護、
  `-1.0 dBFS` ノーマライズ、ステム出力、MCP stdio `audio_render` 往復）全 PASS。

## 26. Audio Track サポート（Phase A1〜A4）

Suno でステム分離したトラックの同期再生・A/B 比較・MIDI 変換・最終ミックスダウンを
主用途とし、案 A（`Song.audio_tracks` 分離）＋サイドカー JSON（`<stem>.rcm98.json`）＋
`numpy`/`sounddevice` リアルタイム再生（Phase A2）の方針で段階実装する。

### 26.1 Phase A1：データモデル・サイドカー保存・オフラインミックス・MCP（2026-12-27 実装）
- **モデル（`rcm98/model.py`）**：
  - `AudioClip`（`path`, `start_meas`, `start_tick`, `offset_ms`, `trim_in_sec`,
    `trim_out_sec`, `fade_in_sec`, `fade_out_sec`, `gain_db`）と
    `AudioTrack`（`name`, `muted`, `solo`, `gain_db`, `pan`, `clips`）を追加。
  - `Song` に `audio_tracks`, `audio_offset_ms`（全ステム共通頭出しオフセット）,
    `audio_latency_ms`（Phase A2 用同期補正値）を追加。
  - 横断 SOLO 判定ヘルパー（`any_solo` / `track_audible` / `audio_track_audible`）を導入し、
    `expand_song()`・`player.py`・`render.py` のすべてで MIDI / Audio 横断 SOLO を統一。
  - `UndoStack` に `audio_tracks` / `audio_offset_ms` / `audio_latency_ms` を統合。
- **サイドカー永続化（`rcm98/format_project.py`）**：
  - `<stem>.rcm98.json`（UTF-8）で AudioTrack 構成・オフセットを保存・読込し、
    `.rcp`/`.r36`/`.g36`/`.mid` のバイナリ互換性を 100% 維持。
  - 音声パスはサイドカー基準の相対パス（親 2 階層以内）で保存し、ファイル欠落時は
    `song.warnings` へ警告を出して安全に続行。AudioTrack 無しの純 MIDI 曲保存時は
    サイドカーを生成しない。
  - `probe_audio_file()`（`ffprobe`、`.wav` は `wave` フォールバック）を追加。
- **オフラインミックスダウン（`rcm98/render.py`）**：
  - `ffmpeg` の `filter_complex`（`atrim`/`asetpts`/`afade`/`volume`/`pan`/`adelay`/`amix normalize=0`）
    で FluidSynth 出力 WAV と可聴 AudioClip 群をサンプル精度でミックス。
  - 負の `audio_offset_ms + clip.offset_ms` は先頭トリム（頭出し）として処理。
  - MIDI ノート 0 件（または `only_audio_idx` 指定）のときは FluidSynth を呼ばず
    SoundFont 不要で直接レンダリング。
  - `render_stems()` は `trk01_...` に加え `aud01_...`（タイムライン位置合わせ済み）を出力。
- **Controller / MCP 統合（`rcm98/controller.py` / `rcm98/mcp_server.py`）**：
  - `song_info` に `audio_offset_ms`, `audio_latency_ms`, `audio_tracks` を追加。
  - 新規ツール `audio_track_op`（`list`/`add`/`import_dir`/`config`/`remove`/`clear`/`set_offset`/`clip_add`/`clip_edit`/`clip_remove`）を追加（計 22 ツール＋3 リソース）。
  - `audio_render` に `include_audio: bool = True` を追加。
- **検証**：`tests/check_audio_track.py`（モデル・Undo・横断 SOLO・サイドカー往復・
  `ffmpeg` ミックスダウン／ステム出力・負オフセット頭出し・Audio-only レンダリング・
  MCP stdio `audio_track_op` 往復）。

### 26.2 Phase A2：リアルタイム再生エンジン＆ MIDI 同期（2026-12-27 実装）
- **依存**：`.venv` へ `numpy` / `sounddevice` を導入（`libportaudio.so.2` + PipeWire 利用）。
- **エンジン（`rcm98/audio_engine.py`）**：
  - `AudioCache`：`ffmpeg` で 44.1 kHz stereo float32 PCM にデコードしキャッシュ
    （32 MB 超は一時ファイル + `np.memmap`）。Phase A3 波形描画用の 10 ms 単位
    min/max ピークキャッシュ `get_peaks()` も内蔵。
  - `AudioEngine`：全 AudioClip を `render.py` と同一のテンポマップ・オフセット規則で
    事前解決し、`sounddevice.OutputStream` コールバックでリアルタイムミックス。
    ライブ MUTE/SOLO（MIDI 横断）・Gain・Pan 変更時はブロック単位の線形ゲインランプで
    クリックノイズを防止。`audio_latency_ms` による再生同期補正に対応。
  - `audition_clip()` による単発試聴、決定論的テスト可能な `render_block()` を提供。
- **Player 同期（`rcm98/player.py`）**：
  - `Player._run()` 内で `audio_engine.start()` 完了直後に `start_wall` を取得し、
    デコード/ストリーム起動遅延による MIDI 先走りを防止。
  - ループ折り返し時は `audio_engine.seek()` でストリームを閉じずに即座に頭出し。
  - `_effective_end_tick()` により、MIDI が空で Audio Track のみの曲でも末尾まで再生。
  - `audio_tracks` が空の純 MIDI 曲では PortAudio ストリームを開かない。
- **検証**：`tests/check_audio_engine.py`（デコード/ピークキャッシュ、ミックス/ゲイン/パン、
  ライブ MUTE/SOLO スムージング、負オフセット頭出し、`audio_latency_ms`、フェード、
  `Player` 統合再生・ループシーク・Audio-only 再生）。

### 26.3 Phase A3：TUI Audio Track 表示・追加 UI・波形＆数値編集画面（2026-12-27 実装）
- **トラック画面（`rcm98/app.py`）**：
  - `song.audio_tracks` が非空のときのみ `--- AUDIO TRACKS ---` セパレータと `A1, A2...` 行を
    MIDI トラック群の下に統合表示（純 MIDI 曲の描画は従来と完全同一）。
  - `A` キーサブメニュー（`1:ADD-FILE / 2:IMPORT-DIR / 3:GLOBAL-OFF / 4:LATENCY`）と
    拡張ファイルブラウザ（`audio_file` / `audio_clip` / `audio_dir` での `I` フォルダ一括インポート）。
  - Audio 行上では `T`（MUTE）/ `Space`（SOLO）/ `E`（名前）/ `K`（Gain dB）/ `O`（Pan）/
    `S`（Offset ms）/ `+/-`（±1 dB）/ `D`（削除・クリップ追加等）/ `Enter`（Audio 編集画面）が動作。
- **Audio 編集・波形画面（`screen == "audio_edit"`）**：
  - 上半分：`AudioCache.get_peaks()`（10 ms min/max）を用いたブロック文字の対称波形表示、
    小節境界軸、`[ ]` ズーム（1/2/4/8/16 小節）、`PgUp`/`PgDn` スクロール、再生位置カーソル `│`+`▲`、
    `Z` ワイドビュー対応。
  - 下半分：クリップ数値リスト（`MEAS/TICK/OFFms/IN/OUT/GAIN/FI/FO`）のフィールド選択・
    `+/-`（小ステップ）・`</>`（大ステップ）・`Enter` 直接入力・`N` 試聴・`A` クリップ追加・`X` 削除。
- **検証**：`tests/check_audio_tui.py`（80×25 `pty` + `pyte` E2E）。

### 26.4 Phase A4：Audio → MIDI 変換＆外部 MIDI 取り込み（2026-12-27 実装）
- **隔離環境（`.venv-a2m`）**：Python 3.11 ベースの専用 venv に `basic-pitch[onnx]` を導入し、
  本体の Python 3.14 `.venv` と分離して CLI 連携。
- **変換モジュール（`rcm98/audio_to_midi.py`）**：
  - `basic_pitch`（ポリフォニック、`--model-serialization onnx`、`.venv-a2m/bin/basic-pitch`）
  - `mono`（内蔵純 `numpy` YIN ピッチ検出：Vocals / Bass / Lead）
  - `drums`（内蔵純 `numpy` 3 帯域スペクトルフラックス・オンセット検出：Kick 36 / Snare 38 / HiHat 42 → CH10）
  - `external`（`RCM98_A2M_CMD` 環境変数フック）
  - `import_midi_tracks()`（Suno Studio `audio-midi` 等の外部 `.mid` を `time_base` 自動変換して空き MIDI トラックへ取り込み）
  - 出力は曲テンポマップ・`audio_offset_ms`・`quantize`（既定 16 分）に揃えて各小節 `ΣST == nominal` を厳密保証。
- **Controller / MCP / TUI 統合**：
  - `audio_track_op` に `op="to_midi"`（`mode`, `target_track`, `quantize`）と `op="import_midi"` を追加（計 22 ツール維持）。
  - TUI では Audio 編集画面の `C` キーおよびトラック画面 `D`→`m` から非同期実行・Undo 対応取り込み。
- **検証**：`tests/check_audio_to_midi.py`（内蔵 `mono`/`drums`、`basic-pitch` ポリフォニック変換、
  異 `time_base` `.mid` インポート、`SessionController` + Undo/Redo）。

---

## 27. シンセプラグイン＆音声リターン型 3 バンド EQ ミキサー（2026-12-28 実装）

- **内部解像度 TB480 ＆ 小数テンポ**：`INTERNAL_TIME_BASE = 480` へ統一し、読込時に `rescale_song_time_base()` で無 drift リスケール。小数 BPM 保持および `fit_tempo` / コード解析 / セクションマーカー / 2 テイクコンピングを統合。
- **シンセプラグイン機構（`rcm98/synth_plugin.py`, `plugins/fluidsynth/`）**：
  - `manifest`（`plugin.json`）＋サブプロセス分離、`realtime` / `offline` 能力宣言（`gm` / `gs` / `mt32` / `bank_select` / `sysex_passthrough` / `bend_range_default` / `latency_ms` / `audio_return`）。
  - 既定プリセット：`FluidR3 GM`、`GeneralUser GS`、`TimGM6mb`（`F9` ピッカーおよびサイドカー `sidecar_extras["synth"]` 永続化）。
- **音声リターン型ミキサー＆ 3 バンド EQ（`rcm98/mixer.py`, `rcm98/_mixer_dsp.c`）**：
  - 単一 `libfluidsynth.so.3` インスタンスからトラック別 Dry と独立 Reverb/Chorus を分離取得し、`200Hz / 1kHz (Q=0.707) / 4kHz` の DF2T バイカッド EQ（C カーネル高速化＋Python フォールバック）を適用。
  - リアルタイム再生とオフラインレンダリングで同一のコンパイル済みタイムラインと DSP を共有し、完全一致（`corr=0.99999999`）を実現。
  - 80×25 ミキサー画面（`F`/`Tab`、`VOL`/`PAN`/`LOW`/`MID`/`HI`/`REV`/`CHO`、固定 `MASTER` 行、停止中 `FADER` / 再生中 `METER`）。
  - **MCP 統合**：`mixer_op`（`list`/`set`/`batch_set`/`reset`、計 23 ツール＋3 リソース）を追加。
- **GSD / CM6 パートパラメータ再生反映 & 統一 PRG 表示**：
  - `parse_gsd_part_params` / `parse_cm6_part_params` で抽出した音色・バンク・音量・パン・リバーブ・コーラス・ベンド幅を `mixer.py` / `render.py` / `audio_engine.py` へ反映し、FX Reset 再アサートとライブ CC91/CC93 ガードを導入。
  - `GM` / `MT-32` / `MT-32->GM` / `DRUM` 統一インストリストピッカー（`O`）をトラック画面・編集画面に統合。
- **検証**：`tests/check_synth_plugin.py`、`tests/check_mixer.py`、`tests/check_tb480.py`、`tests/check_float_tempo.py`、`tests/check_chords.py`、`tests/check_tempo_fit.py`、`tests/check_cleanup_and_ab.py`。

---

## 28. 非破壊 GSD / CM6 コントロールファイルエディタ & Bake-to-Track（2026-12-29 実装）

- **データモデル（`rcm98/model.py`, `rcm98/format_rcp.py`）**：
  - `Song` に `ctrl_raw`（`bytearray`）/ `ctrl_paths` / `ctrl_dirty` を追加し、`UndoStack` で `ctrl_*`・`gsd_part_*`・`cm6_part_params` を完全スナップショット・復元。
  - GSD 最小サイズ判定を `0x0A71` → `0x0A6A` に緩和し、末尾パディング 3B 欠けの `GRAD95.GSD`（2670B）を救済。
- **コアモジュール（`rcm98/format_ctrl.py`）**：
  - 構造体からの再シリアライズではなく生バイト列オーバーレイ編集とし、未編集の予約バイトや CM6 ユーザー音色 4 パーシャルを 100% バイナリ互換で往復保存。
  - ファクトリ Init テンプレート：`new_gsd_bytes()`（2673B、`HAPPY.GSD` 由来の SC-55 工場出荷ドラムマップ 328B 内蔵）と `new_cm6_bytes()`（22601B、CM-64 構成）。
  - GSD（System/FX、16 パート基本・詳細、Voice Reserve、Drum Map 1/2）および CM6/MTD（LA System/Comment、9 パート、Rhythm 64+21 鍵、Timbre Memory 64 スロット名、CM-32P PCM 6 パート）のアクセサと個別 Roland DT1 SysEx 生成関数。
  - **Bake-to-Track (`bake_ctrl_to_song`)**：Init テンプレートとの差分のみの個別 Roland DT1 SysEx（`TR_EXCL`, `st=0`）＋初期 PC/CC/RPN（CM6 パンは GM 反転）をトラック先頭へ埋め込み、制御ファイル参照を解除して 1 ファイル完結化（`ΣST` 不変）。
- **TUI（`rcm98/app.py`）**：`F8` → `3:GSD-EDIT` / `4:CM6-EDIT` から起動する 80×25 フルスクリーンエディタ（GSD 4 タブ / CM6 5 タブ）。Instrument Picker、File Browser（`ctrl_load`/`ctrl_save`）、`N`/`Space` 試聴、`W` 保存、`I` Init 初期化、`B` Bake-to-Track 確認、Undo/Redo 同期、`.rcp`/`.g36` 保存時の未保存制御ファイル同伴保存を統合。
- **MCP 統合（`rcm98/controller.py`, `rcm98/mcp_server.py`）**：
  - 新規ツール `ctrl_file_op`（`info`/`create`/`load`/`save`/`set_system`/`set_part`/`set_drum`/`set_timbre_name`/`bake`）を追加し、**全 24 ツール＋3 リソース** 構成へ拡張。
- **検証**：`tests/check_ctrl_editor.py`（コーパス 6 GSD + 3 CM6 完全一致往復、`GRAD95.GSD` 救済、Init & DT1 チェックサム、タイムライン反映 & Undo、Bake & `.g36` 往復、MCP `ctrl_file_op`、`pyte` 80×25 PTY E2E）。
