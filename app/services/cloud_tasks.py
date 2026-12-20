"""
Google Cloud Tasks クライアント
非同期投稿タスクをキューに追加
"""

import json
import logging
from typing import Dict, Any, Optional, Union
from google.cloud import tasks_v2
from google.protobuf import timestamp_pb2
from datetime import datetime, timedelta
import os

logger = logging.getLogger(__name__)


class GoogleCloudTasksClient:
    """Google Cloud Tasks キュー管理クライアント"""

    def __init__(self, project_id: str, queue_name: str = "posting-queue", region: str = "us-central1"):
        """
        初期化

        Args:
            project_id: GCP プロジェクトID
            queue_name: Cloud Tasks キュー名
            region: リージョン
        """
        self.project_id = project_id
        self.queue_name = queue_name
        self.region = region
        self.client = tasks_v2.CloudTasksClient()
        self.parent = self.client.queue_path(project_id, region, queue_name)

    def add_posting_task(
        self,
        case_data: Dict[str, Any],
        user_id: int,
        scheduled_time: Optional[datetime] = None
    ) -> str:
        """
        投稿タスクをキューに追加

        Args:
            case_data: 案件データ
            user_id: ユーザーID
            scheduled_time: スケジュール時刻（未指定なら即座に実行）

        Returns:
            タスク名
        """

        # register 用ペイロード（action 省略時は poster 側で register 扱い）
        payload = {
            "action": "register",
            "user_id": user_id,
            "case_data": case_data,
            "timestamp": datetime.now().isoformat(),
        }
        return self.add_task(payload, scheduled_time=scheduled_time)

    def add_task(self, payload: dict, scheduled_time: Optional[datetime] = None) -> str:
        """汎用タスク（register / update / delete）を Cloud Tasks に投入。

        payload には action を含めること。受け先は Cloud Run の /tasks/execute。
        LocalTaskQueue.add_task と同一シグネチャで、本番はこちらが使われる。
        """
        # Cloud Run 相手先 URL（環境変数から取得）
        cloud_run_url = os.getenv(
            "CLOUD_RUN_URL",
            "https://us-central1-{}.cloudfunctions.net/poster".format(self.project_id)
        )

        task: Dict[str, Any] = {
            "http_request": {
                "http_method": tasks_v2.HttpMethod.POST,
                "url": cloud_run_url,
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps(payload).encode(),
                "oidc_token": {
                    "service_account_email": f"{self.project_id}@appspot.gserviceaccount.com"
                },
            }
        }

        if scheduled_time:
            timestamp = timestamp_pb2.Timestamp()
            timestamp.FromDatetime(scheduled_time)
            task["schedule_time"] = timestamp

        try:
            response = self.client.create_task(request={"parent": self.parent, "task": task})
            task_name = response.name
            logger.info(f"✅ タスク作成({payload.get('action')}): {task_name}")
            return task_name
        except Exception as e:
            logger.error(f"❌ タスク作成失敗: {e}")
            raise

    def get_queue_stats(self) -> Dict[str, Any]:
        """
        キューの統計情報を取得

        Returns:
            キュー統計
        """
        try:
            queue = self.client.get_queue(request={"name": self.parent})
            return {
                "name": queue.name,
                "state": queue.state,
                "task_count": getattr(queue, "task_count", None),
                "created_time": queue.create_time,
            }
        except Exception as e:
            logger.error(f"❌ キュー統計取得失敗: {e}")
            raise


class LocalTaskQueue:
    """
    ローカル開発用タスクキュー
    Cloud Tasks の代わりにメモリ内キューを使用
    """

    def __init__(self):
        """初期化"""
        self.tasks = []

    def add_posting_task(
        self,
        case_data: Dict[str, Any],
        user_id: int,
        scheduled_time: Optional[datetime] = None
    ) -> str:
        """
        タスクをメモリキューに追加

        Args:
            case_data: 案件データ
            user_id: ユーザーID
            scheduled_time: スケジュール時刻

        Returns:
            タスク ID
        """

        task_id = f"local-task-{len(self.tasks)}"
        task = {
            "id": task_id,
            "user_id": user_id,
            "case_data": case_data,
            "created_at": datetime.now().isoformat(),
            "scheduled_at": scheduled_time.isoformat() if scheduled_time else None,
            "status": "pending"
        }
        self.tasks.append(task)
        logger.info(f"📋 ローカルタスク追加: {task_id}")
        self._dispatch_local({"user_id": user_id, "case_data": case_data,
                              "action": "register"}, task, task_id)
        return task_id

    def add_task(self, payload: dict) -> str:
        """汎用タスク（register/update/delete）をキュー追加＋ローカル即実行

        payload に action を含めること。本番では Cloud Tasks → /tasks/execute。
        """
        task_id = f"local-task-{len(self.tasks)}"
        task = {"id": task_id, "payload": payload, "status": "pending"}
        self.tasks.append(task)
        logger.info(f"📋 ローカルタスク追加({payload.get('action')}): {task_id}")
        self._dispatch_local(payload, task, task_id)
        return task_id

    def _dispatch_local(self, payload: dict, task: dict, task_id: str) -> None:
        """ローカル開発ではタスク追加と同時にバックグラウンドで実行
        （本番の Cloud Tasks → /tasks/execute と同じ処理を in-process で行う）"""
        try:
            import asyncio
            from app.services.poster import execute_task
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(execute_task(payload))
                task["status"] = "dispatched"
                logger.info(f"🚀 ローカル実行開始（バックグラウンド）: {task_id}")
            else:
                logger.warning("イベントループ未稼働のためタスクは保存のみ")
        except Exception as e:
            logger.error(f"ローカル実行の起動失敗: {e}")

    def get_queue_stats(self) -> Dict[str, Any]:
        """キュー統計"""
        return {
            "task_count": len(self.tasks),
            "pending": len([t for t in self.tasks if t["status"] == "pending"]),
            "completed": len([t for t in self.tasks if t["status"] == "completed"])
        }


def get_task_client() -> Union[GoogleCloudTasksClient, LocalTaskQueue]:
    """
    タスククライアントを取得
    環境に応じて Cloud Tasks または ローカルキューを返す
    """

    gcp_project_id = os.getenv("GCP_PROJECT_ID")
    # 🔴 GCP_PROJECT_ID は Firestore のプロジェクト指定にも使うため、Cloud Tasks の
    # 使用可否は「本番（= Firestore エミュレータを使っていない）」かどうかで判定する。
    # ローカル開発（FIRESTORE_EMULATOR_HOST 設定時）は常にローカルキュー。
    in_emulator = bool(os.getenv("FIRESTORE_EMULATOR_HOST"))

    if gcp_project_id and not in_emulator:
        # キューのリージョンは CLOUD_TASKS_LOCATION で指定（未設定は従来の us-central1）。
        # 🔴 2026-12-20: 東京の Cloud Run から米国のキューへ投入すると投稿ボタンの応答に
        #    太平洋往復が乗るため、asia-northeast1 に同設定の posting-queue を作成して移行。
        region = os.getenv("CLOUD_TASKS_LOCATION") or "us-central1"
        logger.info(f"🌩️ Cloud Tasks クライアントを使用 (region={region})")
        return GoogleCloudTasksClient(gcp_project_id, region=region)
    else:
        logger.info("📋 ローカルタスクキューを使用")
        return LocalTaskQueue()
