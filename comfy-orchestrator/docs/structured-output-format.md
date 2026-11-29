# LLM構造化出力（JSON / TOON）

設定の「LLM構造化入力」と「出力形式」は独立。config.json の llm.structured_output_format = json | toon。従来の設定の既定値は json（後方互換と比較検証）。標準ランチャー（run_gui.bat）が起動時にGUIと同じPython環境へ次の依存を自動導入する。直接GUIモジュールを起動する開発環境では手動導入も可能。

```powershell
python -m pip install toon-format==1.2.0 "jsonschema>=4.23,<5"
```

- TOON出力は OpenAI互換の response_format(JSON Schema制約)を外し、同じスキーマを最終system指示に添付する。LM Studio native chatの思考設定・温度・画像入力・出力予算は変更しない。入力TOONの説明と出力指示を分離。
- 公式Pythonの loads(strict=True) でデコードし、Python dictを得る。完全なTOON文書（または全体を囲うTOON/無指定コードフェンス）のみ受け入れる。JSON形式へのフォールバック、不正なカウントや重複キーの黙認はしない。jsonschema Draft 2020-12で型・必須項目・配列制約等を検証後、既存の用途別バリデータに渡す。保存JSON、ComfyUIグラフ、プロンプト本文、既存履歴は変更しない。
- 共通request_validatedとrequest_compatibleへ統合。対象: 通常画像生成、二段階照合、画像調整と基準/構図認識、キャラ特徴抽出・統合・修正、プロンプト変換/修正/翻訳、H3と旧長尺計画の構造化LM Studio応答。Ollamaは従来どおり。動画の入力形式は今回変更しない。
- TOON構文/スキーマ/共通経路内の用途別検証失敗時、最大1回同じTOON形式で再試行。空の最終回答、明示的な打ち切り、通信障害・キャンセルは既存の停止方針を維持（HTTP待機自体は強制中断しない）。一部の用途別検証は従来どおり呼び出し元で実施されるのでその段階では再試行しない。依存未導入は明示エラー。TOONで厳格なスキーマを課すため、従来のJSONで許容していた説明欄の形式違反等は再試行または停止する場合がある。
- 使用量DBに structured_output_format と validation_error_kind (decode/schema/domain/incomplete) を追加。入出力形式で集計分離。TOONリクエストの用途はresponse_formatを送信しなくても内部ContextVarで記録。推論リクエストの実測IN/OUT、時間、再試行、復号/Schema失敗をCSV・運用情報で確認。旧データは不明のまま。本文や画像は使用量DBに保存しない。
- キャッシュキーに設定・実装のハッシュが含まれる。比較検証では解釈キャッシュをOFF。すでに保存された翻訳/生成結果の再利用は推論リクエストではない。入力JSON→出力JSON / TOON→JSON / TOON→TOON 等で比較し、形式成功率・総トークン・所要時間・意味の忠実性を測定する。
- 追加のsystem指示やschema提示の分だけ入力が増え得る。TOON出力が常に速い・安い・正確とは限らない。実機検証を行う。
