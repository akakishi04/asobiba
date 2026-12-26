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
