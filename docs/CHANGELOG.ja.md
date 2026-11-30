[English](../CHANGELOG.md) | [简体中文](CHANGELOG.zh-CN.md) | [日本語](CHANGELOG.ja.md)

---

# 変更履歴

## 2.2.0 — 未リリース

- リリース準備では `bootstrap.py --list` でプロファイルを一覧できます。2.2.0 は登録済みの native-v21 を使用します。安定版の Core と Full の配布対象は macOS ARM64、Linux AMD64、Windows AMD64 です。ノンブロッキング TCP は全 6 AOT ターゲット、Reactor は Linux と macOS、ネイティブスレッドと Channel は Linux AMD64 と macOS ARM64 で利用できます。
- プログラム内に `yuzuru` がなくても、両コンパイラーが可変データの送信とワーカーのキャプチャを検査します。再送時は送受信結果のフラグを確認してから、返された値を新しい変数に束縛します。[移行例](concurrency.md#using-threads-in-220)
- Linux AMD64 ではファイルの読み書き、標準入力のポーリング、子プロセスの終了待ちの間も GC が進行します。[TCP テレメトリーのサンプル](../examples/telemetry/README.md) は入力サイズに上限のある UTF-8 受信プログラムを Core と Full でビルドする手順を示します。

## 2.1.2 — 2026-11-10

- v2.1.2 の Core と Full は macOS ARM64、Linux AMD64、Windows AMD64 向けに配布されています。[リリース成果物](https://github.com/mio-kobo/mio/releases/tag/v2.1.2)

## 2.1.1 — 2026-11-10

- **Full** は完全な Bunko 標準ライブラリーを組み込んだ単一の自己完結型ネイティブコンパイラーになりました。外部 `bunko/` ディレクトリーなしで動作し、すべての `kiso/...` インポートを直ちに利用できます。実行ファイル単体を別のディレクトリーや互換性のあるコンピューターへコピーしても動作します。
- **Core** は Bunko を組み込まない小型コンパイラーのままです。既存の動作と明示的な外部 Bunko のサポートは変わりません。
- Bunko の解決順は `--bunko-root`、`MIO_BUNKO`、Full 内蔵 Bunko、Core と旧配置向けの実行ファイル隣接 `../bunko` です。無効な明示ルートは従来どおりフォールバックせずエラーになります。
- Mio ネイティブのリソース生成器は、テストと過去のドット付きスナップショットを除くすべての本番 `kiso/` ソースを含めます。Full と Core は別々のネイティブ固定点チェーンでビルドされ、バイナリーの SHA-256 は意図的に異なります。
- リリースアーカイブ、Docker イメージ、パッケージマネージャー検証は、Full の内蔵 Bunko と外部ライブラリーツリー不在を前提とします。移動した Full 実行ファイルから `kiso/math`、`string`、`array`、`bytes`、`io`、`fs`、`encoding/json`、`regexp`、`crypto/sha256`、`os`、`net/tcp` をインポートするプログラムを自動テストでコンパイル・実行します。
- 言語構文、Mochi 形式、Native AOT 出力、ユーザープログラムのパッケージング動作は変更していません。

## 2.1.0 — 2026-11-07

- Windows AMD64 は Winsock によるブロッキング IPv4 TCP に対応します。ネイティブ CI では TCP パッケージのテストと 2 プロセス間のエコーテストが必須です。
- 安定版の Core と Full には、タグのソースからのビルドと、配布するコンパイラのハッシュを Trusted GF4 ブートストラップおよびネイティブ固定点に結び付ける署名付き検証記録が必要です。パッケージマネージャー用のメタデータを生成する際に、この記録を検証します。本番用の Trusted GF4 ブートストラップは検証待ちです。
- 検証状況は [v2.1.0 リリースノート草案](releases/v2.1.0.md)を参照してください。

## 2.1.0-rc.1 — 2026-11-07

### 配布とリリース状況

- 最初の 2.1 リリース候補です。安定版ではありません。macOS ARM64 が主要ターゲットで、Linux／Windows AMD64 は実験段階です。
- 3 ターゲットの Core／Full アーカイブと、自己完結した Windows インストーラーを提供します。Full は外部 Bunko ソースを含み、Core の標準ライブラリ利用には外部 Bunko が必要です。インストール後に Go／Python は不要です。
- 実行ファイルの実際の位置に基づく Bunko 検出、明示指定の優先順位、移動後の実行、統合ツール、実際のパッケージマネージャーのライフサイクルを検証します。
- RC の正確なバージョンとソースコミットはネイティブコンパイル前に設定します。安定版パッケージ公開は引き続きプレリリースを拒否し、本物の Trusted Seed PASS 証拠を必要とします。
- 制限：Windows TCP は未対応、Linux／Windows の浮動小数点値の直接 `chant` は未対応（`convert.format_float64/32` を利用可能）、macOS は ad-hoc 署名のみで notarization は未実施です。並行 Old-GC は既定では無効です。

### Runtime ABI とネイティブツールチェーン

- Runtime ABI 契約 **RA-1**（[docs/runtime-abi.md](runtime-abi.md)、`bunko/kiso/runtime/abi`）：darwin-arm64、linux-amd64、windows-amd64 に共通する保証（正確なルート追跡、オブジェクトの生存期間、メモリ安全性、すべての参照書き込み経路）を規定しました。既存の 2 種類のオブジェクトレイアウトは、それぞれ Darwin の Object ABI v1（世代別 GC）と Linux／Windows の x64-marksweep-v1 というプロファイルとして命名しました。オブジェクトレイアウト自体は変更していません。
- `mio build --gc-stress` はターゲットごとの GC ストレスモードを選択します。
- 契約テスト（`tests/runtime-abi`）と VM／ネイティブの差分テスト群（`tests/native-differential`）を、3 つのターゲットでデフォルト設定と `--gc-stress` 設定の両方でネイティブ実行します。
- 共有のネイティブ型解析で 2 件の問題を修正しました。自己参照する Nullable 構造体が再帰的な型結合の際に null 許容性を失い、`nil` 判定が「非 nil」に最適化されていた問題と、最初に `mu` と判定されたグローバル変数が初回のフィールド参照で解析に失敗する問題です。どちらも全ネイティブバックエンドに影響していました。
- Linux／Windows のランタイムトラップメッセージの長さを修正しました。`nil reference` と `index out of range` は途中で切れ、`invalid call` は長すぎる状態でした。

- **動作変更（darwin-arm64）：** ネイティブプログラムの終了時に、最後のトップレベル式文の値を自動表示しなくなりました。コンパイル済みプログラムが出力するのは、どのターゲットでも明示的な `chant` の内容だけです。参照実装の `mio run` では REPL 風の表示を引き続き利用できます。
- Darwin ランタイム：OS のメモリプレッシャーレベルを毎回の割り当てで問い合わせるのをやめ、最大 256 回の割り当てごと、および各 GC 後に再取得するようにしました。従来は割り当てごとに `sysctlbyname` を呼び出しており、割り当ての多いプログラムでは実行時間の約 3 分の 1 をカーネル内で費やしていました。この変更には未使用だったメタデータワード（オフセット 2880）を使っています。

### CI

- `.github/workflows/native.yml`（Full からも実行）：`ubuntu-24.04`、`macos-15`、`windows-2025` 上で、ネイティブコンパイラと CLI の固定点、ネイティブ `mio test`、Runtime ABI 契約、差分テスト群を確認し、Runner の OS／アーキテクチャ、Stage A の SHA-256、各ステージのハッシュを記録します。Stage A は go-hosted（Go 参照 VM が Mio 製 Linux lowering を実行）で、信頼済み GF4 Native Seed は `NOT_RUN` と記録されます。

### 削除

- Go 製 AOT バックエンドと関連ツール（Go+C の Linux ランタイム blob を含む `internal/aot`、`cmd/mochi-aot`、`cmd/mochi-aot-audit`、`examples/aot_m8..m10` のジェネレーター）、Go M18／BCD スクリプト、アーカイブ済みの Go リリースワークフロー、および CI モジュール `go-aot-reference`、`legacy-bootstrap`、`go-aot-linux-amd64`、`go-linux-native`、`linux-runtime-reference` を削除しました。それらのネイティブ検証は Mio 製ネイティブワークフローに移行しました。Go の参照フロントエンドと VM は、go-hosted Stage A のホストおよび VM の比較対象として残っています。
