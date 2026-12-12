# Herdr の端末実行と対象照合

[English](runtime-herdr.en.md) · [開発者向け文書](README.md)

Herdr は端末とそのプロセスを管理します。Orrery Telemetry は ORRERY Mail の登録、予約、通知、会話の対応付けを管理します。端末を開く、入力する、閉じる操作は、現在の端末と ORRERY Mail 登録主体との対応を照合します。Herdr 内の表示名は照合の根拠にしません。

## 導入

macOS または対象 WSL ディストリビューション内で、[`scripts/build-herdr.sh`](../scripts/build-herdr.sh) を使って固定した Herdr のソースをビルドします。ビルドした実行ファイルを `AGENTSTACK_HERDR_BIN` に絶対パスで指定します。インストーラーは socket API schema と直接 attach の入口を検査し、選んだパスをサービス用に保存します。端末の入力欄と接続状態を照合する API が必要です。

Telemetry のチェックアウトで Rust/Cargo 1.96.1、Git、Python 3.11 以上、[Zig 0.16.0](https://ziglang.org/download/#release-0.16.0) を使います。Zig が `PATH` にない場合は `ZIG` に実行ファイルを指定します。ビルドの出力先には未作成のファイル名を指定します。

```sh
herdr_bin="$HOME/.local/bin/orrery-herdr"
./scripts/build-herdr.sh "$herdr_bin"
AGENTSTACK_HERDR_BIN="$herdr_bin" ./scripts/install.sh --project-key /absolute/project/path --dry-run
```

通常の ORRERY 実行で使う socket は `AGENTSTACK_RUNTIME_DIR` 配下の `herdr/herdr.sock` です。明示した `AGENTSTACK_HERDR_SOCKET` を使う場合は、この ORRERY 環境専用の短い絶対パスにします。親ディレクトリは所有者だけがアクセスでき、socket とサーバーの起動を照合できる必要があります。長すぎるパスは `agentstack-doctor` で診断できます。Orrery Telemetry は自分の端末実行環境から必要時にサーバーを起動します。

保護された global runtime は、正規の AgentStack ホームと Mail インスタンスから固有の endpoint を決めます。保護された fresh runtime は専用の endpoint を使います。`AGENTSTACK_HERDR_SOCKET` が適用されるのは legacy runtime の起動です。

## 切り替え

既存の端末セッションは作成元の端末サーバーに残ります。作業を終えるか保存してから、`install.sh --dry-run` で切替内容を確認し、インストール後に通常の起動入口で再開します。ORRERY Mail の保存先やプロバイダーの会話履歴は既存のものを使います。旧 watcher が standalone で動いていると表示された場合は、その watcher だけを停止してから再実行してください。

`uninstall.sh --purge-data` の実行前に、記録済みの Herdr endpoint を停止します。端末での作業を終えたら、このインストールが起動した通常のサーバーは `agentstack-herdr stop-server` で停止します。別管理の fresh サーバーは、そのサービスマネージャーから停止します。

`agentstack-doctor` は実行ファイルと API の対応、現在の接続状態を報告します。初回起動前には管理サーバーがまだない場合があります。

## 作業スペースの分離

通常の ORRERY では人間の入力端末を子の実行先と分けます。子の起動時に専用 workspace を作り、そこで稼働する子への通知と依頼には Herdr の `agent.prompt` を一度だけ使います。人間の下書き確認や貼り付け後の Enter 操作は挟みません。別の workspace に移動した端末への自動入力は停止します。Herdr の送信受理と AI agent による Mail の受領・処理は別の事象です。
