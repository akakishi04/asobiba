# ToriiGate 単画像評価（Phase 0–1）

Qwen Image 2.1 用にイラストの観察と日本語指示の解釈を分離する。
最初の評価では既存GUI、LM Studio、ComfyUI、履歴DBを変更せず、
専用コマンドで ToriiGate 0.5 に1枚だけ渡す。画像生成は行わない。

## Windows 11 / NVIDIA / Python 3.12

既存GUIのPython（Pillow、Tk付き）を使う。初回はネット接続と空き容量が必要。
モデル本体と画像用ファイルの合計は約4.66GB。別途CUDA版ランタイムと展開用領域を確保する。
初回取得はGitHubとHugging Faceから。画像は取得完了後に選択する。

```powershell
Set-Location -LiteralPath 'M:\asobiba\comfy-orchestrator'
$env:PYTHONUTF8 = '1'
python -m comfy_orchestrator.torii --setup --pick
```

2回目以降は `python -m comfy_orchestrator.torii --pick` でオフライン実行。
ファイルパスを直接渡してもよい。--home で保存場所を指定したら以降も同じ指定を使う。
既定の .cache/torii はGit管理外。versions.json に初回のリリースとモデル版を固定する。
--setup の再実行で重みのSHA256を再確認する。版を変えるには別の --home を指定する。

## 実行と記録

- Windows x64 CUDA 12.4版 llama-server とDLL、Q6_KとF16 mmprojを使う。配布元のSHA256と照合する。
- ローカルの空きポートで専用プロセスを起動。画像は向き補正、白背景合成、約100万画素以下への縮小後に渡す。
- 標準は8192コンテキスト、GPU層指定99、起動と応答タイムアウト各240秒。--context、--gpu-layers、--timeout で変更可能。
- VRAM不足なら他の推論を終えてから試す。他アプリのモデルを勝手に解放しない。Ctrl+Cで中止可能。
- [公式の指示](https://huggingface.co/Minthy/ToriiGate-0.5/blob/main/scripts/prompts.py)の簡易構造化形式を参考に、人物を配列にした独自形式。実モデルの精度は要検証。
- caption-*.json に全体構図、人物別の描写、画風・効果、起動秒数、推論秒数、サーバーのtimings・usageを保存。total_s は画像変換後から終了処理まで。GPU 0の使用量は約1秒ごとの全プロセス合計の観測最大値。取得不可はnull。
- server.log は毎回上書き。外部共有時はローカルパス、認証情報、入力の記述を確認する。画像自体はレポートに保存しない。

## 評価順

まず単独人物、次に髪色や衣装が異なる2人、最後に髪や手が隠れた構図を使用。
人数、左右、特徴の混同、隠れた部分の捏造、線と塗り、時間、メモリを記録する。
合格後にWD Tagger補助、4B Hereticによる日本語統合、Qwen Image 2.1 PEの有無を同一入力で比較する。
GUI統合、常駐・切替、初回トークン時間の測定、複数画像の統合は次工程。

配布元 [モデル](https://huggingface.co/Minthy/ToriiGate-0.5) ／ [GGUF](https://huggingface.co/mradermacher/ToriiGate-0.5-GGUF) ／ [llama.cpp](https://github.com/ggml-org/llama.cpp/releases)

初回に最新版が nightly-tag.txt のみを配布している場合、SHA256 照合後に指定先のビルドを確認する。見つからない場合は直近10リリースから同一ビルドの CUDA 12.4 本体と DLL が揃ったものを選ぶ。

## 連続測定

`python -m comfy_orchestrator.torii --pick-many` で複数枚を選択する。
サーバーを1回だけ起動し、画像は毎回独立したリクエストで1枚ずつ送る。
各JSONには元ファイル名と共通の起動時間、個別の推論時間を記録する。
起動前とバッチ全体のGPU 0メモリの観測最大値、差分は最後に端末へ表示する。
差分は他プロセスやWindowsの使用量変化も含む。人物配列の要素数はモデルの推定であり実人数は目視で照合する。

## 日本語指示から Qwen Image 用の英語プロンプトを作る

ToriiGate 導入済みの環境で実行。初回の --setup で
[Qwen3.5-4B Heretic Q8_0](https://huggingface.co/saidutta69/Qwen3.5-4B-heretic)
のテキスト用 GGUF（約4.48 GB）だけを取得し、配布元の SHA256 と照合する。
以降は --setup を省略するとオフラインで使える。

```powershell
python -m comfy_orchestrator.qwen_prompt --setup --instruction "雨上がりの港町を描いて"
python -m comfy_orchestrator.qwen_prompt --caption ".cache/torii/caption-123.json" --mode edit --instruction "背景だけ夜に変更"
python -m comfy_orchestrator.qwen_prompt --image "sample.webp" --instruction "衣装を維持して全身を描いて"
```

ファイル名は実際のものに変更する。--caption は過去の単体・一括解析 JSON に対応。
--image は ToriiGate 終了後に Qwen を起動する。指定なしなら文章のみ。
既定の generate は新規生成向け、edit は元画像に対する編集指示を作る。
出力は .cache/torii/prompt-*.json の prompt。指示と観察結果もローカルに保存する。
起動・推論秒数は Qwen のみ。ComfyUI への送信は行わない。

## GUI で要素別に統合

Qwen Image 2.1 または 2512 を選び、日本語の依頼を入力して「要素別…」を開く。
2.1 に元画像を指定すると編集用になる。要素別画面で選んだ追加画像は観察用で、
ComfyUI の編集元はメイン画面の画像のまま。LM Studio はこの経路では不要。

1. 必要なら「元画像を解析」か「別画像から全項目」で一括抽出する。
   簡単な変更なら画像解析を省略できる。行の「画像参照」は別画像のその項目だけを取り込む。
2. 人物は左から #1、#2 の順。別画像の並びが違うときは番号を直す。
   自動は日本語指示を優先、維持は固定、変更は指示欄で新しい内容を指定、
   参照は欄の値を使用、自由はモデルに任せ、除外は書かせない。
   変更・自由・除外の行では旧値を統合モデルに渡さない。
3. 「英文に統合」で確認・修正し「プロンプト欄へ反映」で戻る。
   同一の元画像と反映文なら直前の編集状態を起動中に復元する。
   「直接使用」がオンの間、Qwen Image は入力文を再解釈せずに使う。
   通常の自然文処理に戻るときはチェックを外す。生成操作は別途必要。

.cache/torii/scene-*.json は前処理済み画像と抽出仕様で再利用する。
モデルファイルを同名で交換した場合はこのキャッシュを削除する。
「再解析」は対象項目を重点指定して一度推論し、その行だけ更新する。
prompt-*.json に指示・統合用の各要素と生成英文が残る。
旧 caption JSON には人物別の内訳がないため、初回は元画像の再解析が必要。
維持・除外は言語モデルへの指示であり、ピクセル単位の拘束ではない。
