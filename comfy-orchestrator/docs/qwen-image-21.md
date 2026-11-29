# Qwen-Image 2.1（native）

Qwen-Image 2512とは別グラフ。ComfyUI 0.37.0以降でネイティブ対応し、最新バージョンの利用を推奨する。
[公式モデル](https://huggingface.co/Qwen/Qwen-Image-2.1) / [ComfyUI配布](https://huggingface.co/Comfy-Org/Qwen-Image-2.1) / [公式ワークフロー解説](https://docs.comfy.org/tutorials/image/qwen/qwen-image-2-1)。

配置する初期モデル:
- models/diffusion_models/qwen_image_2.1_int8_convrot.safetensors
- models/text_encoders/qwen3vl_8b_int8_convrot.safetensors
- models/vae/qwen_image_2.1_vae_bf16.safetensors

モデル選択 Qwen-Image 2.1 · INT8。参照画像なしはT2I、参照画像1枚ありはネイティブ指示編集。マスク・ポーズは未対応。参照画像は元サイズを基準に32の倍数へ調整される。編集時はTextEncodeQwenImage21からのlatentを使用し、SDXLのDenoiseスライダーは使用しない。
初期値25 Steps / CFG 1 / Euler / Simple、T2I 1024×1024。CFG 1ではNegativeが使用されない。専用PEはロードしない。
通常T2Iは既存の自然文／タグ保存、モデル比較、T2I画像調整、再生成に対応。ネイティブ編集は通常画面から生成・履歴再生成に対応。画像調整ワークスペースからネイティブ編集へ直接移行する機能、複数参照、RGBA出力選択、GGUF、Turbo固定スケジュールは別工程。
ネイティブ互換の派生safetensorsはモデル管理で「Qwen-Image 2.1互換（native）」へ明示登録。2512用の登録先とは別。ファイル名だけで互換性を推定しない。派生モデルの推奨Steps/CFGはカードに従うこと。公式Qwen Research Licenseおよび各派生モデルの利用条件を確認すること。
