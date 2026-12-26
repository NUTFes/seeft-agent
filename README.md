# seeft-agent
技大祭のシフト作成用エージェントツール

## 正規化レイヤー

シフトの CSV 群を、中間スキーマの JSON に変換します。既定の書式は 44th です。

```bash
uv sync
uv run python -m seeft_normalize.pipeline --data ./docs --day 1日目 --weather 晴れ
uv run pytest
```

出力先は `out/` です。

### 別の年のデータを読む

年ごとに別のフォルダへ CSV を置き、まず `--check` で読めるかを確かめます。
書式の違いは一度にまとめて表示されます。`✗` は直すまで読めない問題、`⚠` は確認が必要な点です。

```bash
uv run python -m seeft_normalize.pipeline --data ./docs/45th --edition 45 --day 1日目 --check
```

列名やファイル名が違うときは、同じフォルダの `format.yaml` に違うところだけを書きます。
書ける項目は `src/seeft_normalize/source_format.yaml` にあります。

```yaml
edition: 45
columns:
  roster: { name: 氏名, bureau: 所属 }
  tasks: { min_staff: 必要人数 }
words:
  present: [○, 就寝]   # 希望に書かれていても出勤できる語
```

必要なのは名簿・全タスク・希望の3種類です。組み終わったシフトは、なくても読めます。
希望は「空欄 = 出勤できる」と読むので、逆の年には使えません。

## ルールの診断

シフトを組む前に、ルールと人数の矛盾や記入漏れを見つけ、局ごとの質問票にします。

```bash
# 記入欄付きの質問票(局ごとに1シート)を作る
uv run python -m seeft_diagnose.diagnose out/intermediate_44th_1日目_晴れ.json --sheet out/質問票.xlsx
# 記入済みの質問票を反映して、診断し直す。残った質問は次の質問票になる
uv run python -m seeft_diagnose.diagnose out/intermediate_44th_1日目_晴れ.json \
  --answers out/記入済み.xlsx --save-schema out/confirmed.json --sheet out/質問票2.xlsx
```

質問票は Excel でも Google スプレッドシートでも記入できます（返すときは .xlsx 形式）。
局ごとに別々のファイルで返ってきたときは、`--answers` に並べて渡します。
読めない回答があれば、反映せずに場所をまとめて表示します。
2回目の回答は、1回目を反映した `confirmed.json` に対して読み込みます。

`--out 診断.md` を付けると、計算の根拠と直し方の候補を含む詳しい結果を出します。
候補の人数を見ると答えが引っ張られるので、質問票には載せていません。

`--past` を付けると、中間スキーマに入っている過去のシフトとも比べます。
質問票を使わずに直すときは、JSON に書いて `--fixes` で反映します（どちらも元の CSV は変わりません）。

```json
[{ "task_id": "T001", "min_staff": 3, "reason": "担当局に確認" }]
```

### 人数の決まっていない業務

人数が3つとも空欄か「気合い」だけの業務には、確認が取れるまで誰も割り当てません。
空欄の業務は、過去のシフトに人が入っていれば、その中央値を適性人数の仮の目安にします。
どちらも質問票で、過去の人数を添えて聞きます。

まだシフトのない年は、前年の同じ日の中間スキーマを渡すと、同じ名前の業務から人数を引きます。

```bash
uv run python -m seeft_normalize.pipeline --data ./data45 --day 1日目 --past out/intermediate_44th_1日目_晴れ.json
```

## 方式B（ソルバー）

```bash
uv run python -m seeft_method_b.run out/intermediate_44th_1日目_晴れ.json --out out/shift.json
```

2段階で作ります。

1. コマごとに、どの局から何人出すかを決める。最低人数の不足がこれ以上減らないことを証明する
2. 個人を割り当て、休憩・移動時間・交代・負担の偏りが良くなるように組み替える（1日分で30秒ほど）

「朝食」「夜 食事」のような食事は、人数の欄を使わず、出勤している人全員に割り当てます。
1人分の長さは30分で、業務ごとに質問票の「食事の長さ」で変えられます（15分単位）。
食事を最低人数より優先し、そのために人が足りなくなった業務は最後に表示します。
食事とみなす名前と、長さの初期値は、データと同じ場所の `format.yaml` で変えられます（`words.meal`、`meal_slots`）。

2 は最低人数の不足を増やしません。人が足りない時間帯は休憩を取れない人が残るので、人数を最後に表示します。
`--steps` を増やすと、時間はかかりますが結果は良くなります。同じ入力なら必ず同じ結果になります。

## 評価レイヤー

シフト表を採点し、hard 違反件数・soft スコア・参照一致度の3つを出します。

```bash
# 参照シフトを自己採点する
uv run python -m seeft_eval.report out/intermediate_44th_1日目_晴れ.json
# 生成したシフトを採点する
uv run python -m seeft_eval.report out/intermediate_44th_1日目_晴れ.json --shift out/shift.json
```

重みと閾値は `src/seeft_eval/scoring_config.yaml` で変えられます。

## シフト表への書き出し

できたシフトを、委員が使っている表の形（1行に1人、15分ごとの72列）にします。

```bash
uv run python -m seeft_export.table out/intermediate_44th_1日目_晴れ.json out/shift.json \
  --out out/シフト表.xlsx out/シフト表.csv
```

- `.xlsx` は見て確認するためのものです。全タスクの「色」の列の色を付け、業務ごとの人数のシートで最低人数に足りないところを赤く、人数が未定か仮のところを黄色にします。
- `.csv` は元の表と同じ列の並びで、スプレッドシートに読み込めます。

不在のセルには、元の表と同じように、希望に書かれた理由がそのまま入ります。配る前に、見せてよい内容か確認してください。
同じ名前のファイルがあれば、手で直した表を消さないように、上書きせずに止まります。

### 手で直した表を確かめる

書き出した表の業務名を Excel やスプレッドシートで書き換えたら、読み直して、直す前と比べます。

```bash
uv run python -m seeft_export.review out/intermediate_44th_1日目_晴れ.json out/shift.json 直した表.xlsx \
  --out out/シフト表2.xlsx --save-shift out/shift2.json --report out/結果.txt
```

変更した人とコマ、新しく起きた問題、なくなった問題、休み方が変わった人、点数の変化を表示します。自動では直しません。

- 2つ目の引数は、その表を書き出すのに使ったシフトです。もう一度直すときは、`--save-shift` で保存したものを渡します。
- 業務名は、書き出した表と同じ名前で書きます。空きは空欄、休憩は「休憩」、不在は「不可」です。セルの結合と行の並べ替えはしてもかまいません。
- 読めない文字や、足りない人・時刻の列があれば、場所をまとめて表示し、何も書き出しません。
- 「業務ごとの人数」のシートや、部門などの列を直しても反映されません。

### 直したところを残して組み直す

手で直したところを固定し、それで起きた問題を、ほかの人を少しだけ動かして直します。10〜30秒ほどかかります。

```bash
uv run python -m seeft_repair.run out/intermediate_44th_1日目_晴れ.json out/shift.json 直した表.xlsx \
  --out out/シフト表2.xlsx --save-shift out/shift2.json --report out/結果.txt
```

組み直しで動かした人とコマ、解けた問題、残った問題とその理由を表示します。`.xlsx` には同じ内容の「変更点」のシートが付きます。
結果は新しいファイルに書くので、気に入らなければ使わずに、元の表に戻れます。

- 直すのは、手直しで新しく起きた問題だけです。直す前からあった人数不足は埋めません。
- 直した人だけでなく、直した業務の人数も減らしません（最大人数を超えた分は除きます）。
- ほかの業務の人数不足やレベル、食事を、直した表より悪くすることはありません。休憩は減ることがあり、その人を表示します。
- 固定したセルは `--save-shift` のファイルに残ります。もう一度直すときに2つ目の引数として渡すと、前に直したところも動きません。
- 2つ目の引数には、直す前のシフトを渡します。`seeft_export.review` の `--save-shift` で保存した直したあとのシフトを渡すと、そこまでの手直しで起きた問題は「前からあった」とみなされ、直りません。

## データの扱い

データと出力は実名を含むため、git の管理外（`docs/`、`out/`、`*.local.json`）に置きます。
希望データが消えている委員をシフト本体から補完するときは、`docs/normalize.local.json` に名前を書きます。

元執行部など、名簿から判定できない休憩免除者も同じファイルに書きます。

```json
{
  "availability_backfill_names": ["姓 名"],
  "rest_exempt_names": ["姓 名"]
}
```
