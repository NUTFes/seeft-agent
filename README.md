# seeft-agent

技大祭（長岡技術科学大学の学園祭）の、実行委員のシフトを自動で作るツールです。

300人規模の委員を、準備日から当日まで15分単位で業務に割り当てる作業は、これまでスプレッドシートで手作業で行ってきました。
このツールは、名簿・業務の一覧・希望を読み込み、必要な人数や休憩などの決まりに沿ったシフト表を作ります。
人数の空欄や決まりの矛盾は、シフトを組む前に見つけて、担当の局への質問票にします。

> [!WARNING]
> 入力と出力には、委員の実名や不在の理由が入ります。
> このリポジトリは公開されているので、データは必ず `docs/` か `out/` に置いてください（どちらも git の管理外です）。
> 詳しくは「[データの扱い](#データの扱い)」を読んでください。

## 全体像

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 420}}}%%
flowchart TB
  subgraph people["集めるもの"]
    direction LR
    roster[/"名簿"/]:::data
    tasks[/"業務の一覧<br/>（時刻・場所・人数・備考）"/]:::data
    wish[/"希望<br/>（参加できない時間）"/]:::data
    past[/"過去のシフト<br/>（あれば）"/]:::data
  end

  subgraph tool["seeft-agent"]
    norm["1. 読み込む"]:::tool
    diag["2. 矛盾や記入漏れを探す"]:::tool
    make["3. シフトを作る"]:::tool
    score["4. 採点する"]:::tool
    export["5. シフト表に書き出す"]:::tool
    repair["6. 直したところを残して<br/>組み直す"]:::tool
  end

  ans(["各局が質問に答える"]):::human
  edit(["シフト作成者が確かめて、<br/>手で直す"]):::human
  done[/"完成したシフト表"/]:::data

  people --> norm --> diag
  diag -->|"質問票"| ans -->|"回答"| diag
  diag --> make --> score
  make --> export --> edit
  edit -->|"直した表"| repair -->|"新しい表"| edit
  edit -->|"問題なし"| done

  classDef tool fill:#dbeafe,stroke:#2563eb,color:#172554
  classDef data fill:#fef3c7,stroke:#d97706,color:#451a03
  classDef human fill:#dcfce7,stroke:#16a34a,color:#052e16
```

🟦 ツールがすること　🟩 人がすること　🟨 データ

人数や決まりの判断と、最後の確認は人がします。
ツールは、条件に合う組み合わせを探す作業と、足りないところや矛盾を見つける作業を受け持ちます。

| 段階 | すること | コマンド（`uv run python -m` に続けて書く） |
|---|---|---|
| 1 | 年ごとに違う書式の表を、共通の形（中間スキーマの JSON）にする | `seeft_normalize.pipeline` |
| 2 | 人数の矛盾や記入漏れを探し、局ごとの質問票を作る | `seeft_diagnose.diagnose` |
| 3 | 決まりに沿って、誰がいつどの業務に入るかを決める | `seeft_method_b.run` |
| 4 | 決まりの違反を数え、休憩や負担の偏りなどを点数にする | `seeft_eval.report` |
| 5 | 委員が使っている表の形で、Excel か CSV に書き出す | `seeft_export.table` |
| 6 | 手で直したところを固定し、それで起きた問題を直す | `seeft_repair.run` |

## 想定する使い方の流れ

技大祭が9月中旬にある年に、シフト作成者がこのツールを使う場合の流れです。
時期はこれまでの手作業での進め方に合わせた目安で、本番のシフト作成にはまだ使っていません。

```mermaid
sequenceDiagram
  actor M as 実行委員
  actor B as 各局
  actor S as シフト作成者
  participant T as seeft-agent

  rect rgba(234, 179, 8, 0.12)
    Note over M,T: 7月 材料を集める
    B->>S: 業務の一覧（時刻・場所・人数）
    M->>S: 参加できない時間と、その理由
  end

  rect rgba(37, 99, 235, 0.12)
    Note over M,T: 8月上旬 決まりを確かめる
    S->>T: 名簿・業務の一覧・希望
    T-->>S: 読めない箇所の一覧
    S->>T: 直したデータ
    T-->>S: 局ごとの質問票
    S->>B: 質問票を送る
    B-->>S: 必要な人数や、入れる人を答える
    S->>T: 回答を反映する
  end

  rect rgba(22, 163, 74, 0.12)
    Note over M,T: 8月中旬から下旬 1日分ずつ作って直す
    T-->>S: シフト表と、人が足りない業務の一覧
    loop 直すところがなくなるまで
      S->>B: 無理がないか見てもらう
      B-->>S: 直してほしいところ
      S->>T: 手で直した表
      T-->>S: 組み直した表と、変更点の一覧
    end
  end

  rect rgba(220, 38, 38, 0.12)
    Note over M,T: 9月 配る
    S->>S: 不在の理由など、見せない情報を消す
    S->>M: 完成したシフト表
  end
```

シフトは1日分ずつ、準備日、1日目、2日目の順に作る想定です。
途中で業務が増えたり希望が変わったりしたときは、元の表を直して、読み込みからやり直します。

### 例：「機材搬入」のシフトが決まるまで

準備日の 10:00〜12:00 にある「機材搬入」を追います。
業務、人名、人数は、すべて架空です。

**1. 質問票で、足りない情報を確かめる**

業務の一覧に人数が書かれていなかったので、ツールが担当の局への質問にします。
局は「回答」から右の欄を埋めて返します。

| 業務 | 今の値 | 回答 | 最低人数 | 適性人数 | メモ |
|---|---|---|---|---|---|
| 機材搬入 | 10:00〜12:00、最低空欄、適性空欄 | 変える | 6 | 8 | 去年は途中から手伝いが入った |

**2. 回答を反映して、シフトを作る**

参加できない時間や、ほかの業務の人数も考えて、6人以上を割り当てます。
次の表は、できたシフト表の一部です（実際の表は15分ごとに列があります）。

| 名前 | 局 | 10:00 | 10:30 | 11:00 | 11:30 |
|---|---|---|---|---|---|
| 架空 太郎 | 総務局 | 機材搬入 | 機材搬入 | 機材搬入 | 機材搬入 |
| 架空 花子 | 総務局 | 機材搬入 | 機材搬入 | 機材搬入 | 機材搬入 |
| 架空 次郎 | 企画局 | 看板設置 | 看板設置 | | |

**3. 手で直し、崩れたところだけ組み直す**

シフト作成者が、11:00 からの太郎さんを「本部待機」に書き換えたとします。
機材搬入が5人に減って最低人数を下回るので、ツールは太郎さんの予定を固定したまま、空いていた次郎さんを入れます。

| 名前 | 局 | 10:00 | 10:30 | 11:00 | 11:30 |
|---|---|---|---|---|---|
| 架空 太郎 | 総務局 | 機材搬入 | 機材搬入 | **本部待機**（手で直した） | **本部待機**（手で直した） |
| 架空 花子 | 総務局 | 機材搬入 | 機材搬入 | 機材搬入 | 機材搬入 |
| 架空 次郎 | 企画局 | 看板設置 | 看板設置 | **機材搬入**（ツールが動かした） | **機材搬入**（ツールが動かした） |

動かした人と時刻は「変更点」のシートに載るので、本人への連絡が必要な人が分かります。
代わりに入れる人がいないときは無理に埋めず、残った問題として理由と一緒に表示します。

## 導入

[uv](https://docs.astral.sh/uv/) と Python 3.12 以上を使います。

```bash
git clone https://github.com/NUTFes/seeft-agent.git
cd seeft-agent
uv sync
```

シフトの元データは、このリポジトリには入っていません。
名簿・業務の一覧（全タスク）・希望の3種類を手元に用意し、`docs/` に置きます。

## 最短の使い方

44th の1日目（晴れ）のシフトを作る例です。

```bash
# 1. 読み込む
uv run python -m seeft_normalize.pipeline --data ./docs --day 1日目 --weather 晴れ

# 2. 矛盾や記入漏れを探し、質問票を作る
uv run python -m seeft_diagnose.diagnose out/intermediate_44th_1日目_晴れ.json --sheet out/質問票.xlsx

# 3. シフトを作る
uv run python -m seeft_method_b.run out/intermediate_44th_1日目_晴れ.json --out out/shift.json

# 4. 採点する
uv run python -m seeft_eval.report out/intermediate_44th_1日目_晴れ.json --shift out/shift.json

# 5. シフト表に書き出す
uv run python -m seeft_export.table out/intermediate_44th_1日目_晴れ.json out/shift.json --out out/シフト表.xlsx
```

質問票に回答がなくても、シフトは作れます。
人数が空欄の業務は、過去のシフトに実績があればその人数を仮の目安にし、なければ誰も割り当てません。
人手が足りない時間帯は最低人数を下回る業務が残るので、作成後に表示される結果を確かめてください。

質問票の回答を反映するときと、手で直した表を組み直すときは、次のようにします。

```bash
# 記入済みの質問票を反映する。以後の 3〜5 には、できた confirmed.json を渡す
uv run python -m seeft_diagnose.diagnose out/intermediate_44th_1日目_晴れ.json \
  --answers out/記入済み.xlsx --save-schema out/confirmed.json

# 手で直した表をもとに、直したところを残して組み直す
uv run python -m seeft_repair.run out/confirmed.json out/shift.json out/直した表.xlsx \
  --out out/シフト表2.xlsx --save-shift out/shift2.json
```

別の年のデータの読み込みや、特定の人を入れる決まりの書き方など、そのほかの使い方は[使い方の詳細](design/usage.md)にあります。

## データの扱い

- 実名を含むファイルは、`docs/`、`out/`、`*.local.json`、`*.local.yaml` のどれかに置きます。どれも `.gitignore` で除外しています。
- issue、PR、テスト、資料の例には、架空の名前を使います。
- 書き出したシフト表には、不在の理由がそのまま入ります。配る前に、見せてよい内容かを確かめてください。

## いまの状況

- 44th と 45th の、それぞれ3日分（準備日・1日目・2日目）のデータで動作を確かめました。本番のシフト作成にはまだ使っていません。
- シフトの割り当てには、LLM ではなく、条件を満たす組み合わせを計算で探すソルバー（OR-Tools）を使っています。
- 備考などに日本語で書かれた決まりを LLM で読み取る機能は、準備中です（[#12](https://github.com/NUTFes/seeft-agent/issues/12)）。
- 人数の空欄などの曖昧な点を、過去のシフトから仮に決めて進める仕組みを検証しています（[#4](https://github.com/NUTFes/seeft-agent/issues/4)）。

## 開発

```bash
uv run pytest
```

元データがない環境では、元データを使うテストは飛ばされます。

| フォルダ | 内容 |
|---|---|
| `src/seeft_normalize/` | 読み込み。年ごとの書式の設定もここにある |
| `src/seeft_diagnose/` | 矛盾や記入漏れの診断と、質問票 |
| `src/seeft_rules/` | 誰を入れるかの決まりと、日本語の決まりの読み取り（準備中） |
| `src/seeft_method_b/` | シフトの作成 |
| `src/seeft_eval/` | 採点。配点は `scoring_config.yaml` で変えられる |
| `src/seeft_export/` | シフト表の書き出しと、手で直した表の確認 |
| `src/seeft_repair/` | 手で直した後の組み直し |
| `src/seeft_synth/` | 採点の検証に使うダミーデータ |
