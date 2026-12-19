# Minbot — Discord 音楽再生 Bot

[한국어](README.ko.md)

Python で開発した Discord 音声チャンネル向け音楽再生 Bot です。YouTube・SoundCloud の検索と再生、複数ユーザーのリクエスト管理を行います。

## 使用技術
Python / discord.py / asyncio / yt-dlp / FFmpeg / JSON

## 主な機能と設計
- サーバー単位の再生キューと再生状態管理
- 再生・停止・スキップ・リピート・シャッフルを操作するパネル
- ユーザー別・サーバー別のキュー上限、コマンドのクールダウン、ロール制限
- JSON によるキューと設定の保存
- 非同期処理による複数リクエストへの対応

## 技術的な課題
ホスティング環境で音源取得時に HTTP 403 やログイン要求が発生したため、Windows PC 上で yt-dlp による確認と FFmpeg によるデコードを行う構成を採用しました。取得に失敗した場合は SoundCloud の公開音源を検索します。別バージョンの曲が選択される場合があります。

## 実行方法
Python 3.11 以上、Node.js 22 以上、FFmpeg を準備し、仮想環境で `pip install -r requirements.txt` を実行します。`.env.example` を `.env` にコピーし、Discord の認証情報を設定して `python bot.py` を実行します。トークンは公開しないでください。

操作コマンド、環境変数、運用上の注意事項は [韓国語の詳細マニュアル](README.ko.md) を参照してください。外部サービスの仕様や利用条件により再生できない場合があります。
