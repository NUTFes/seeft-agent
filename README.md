# seeft-agent
技大祭のシフト作成用エージェントツール

## 正規化レイヤー

44th のシフト CSV 群を、中間スキーマの JSON に変換します。

```bash
uv sync
uv run python -m seeft_normalize.pipeline --data ./docs --day 1日目 --weather 晴れ
uv run pytest
```

出力先は `out/` です。

データと出力は実名を含むため、git の管理外（`docs/`、`out/`、`*.local.json`）に置きます。
希望データが消えている委員をシフト本体から補完するときは、`docs/normalize.local.json` に名前を書きます。

```json
{ "availability_backfill_names": ["姓 名"] }
```
