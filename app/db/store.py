"""Firestore データアクセス層（SQLite からの移行先）

【設計方針】
- Cloud Run のインスタンスは使い捨てのため、永続データは Firestore に保存する。
  Firestore は無料枠が大きく、この規模なら実質 ¥0 かつデータ消失なし。
- 既存コードは整数IDに強く依存（URL /cases/{id} 等）するため、`counters`
  コレクションで**連番の整数ID**を採番して互換性を保つ。
- 案件検索は Firestore の複合クエリ制約（不等式は1フィールドまで）を避けるため、
  user_id（管理者は全件）で取得後に **Python 側でフィルタ**する。件数が少ない
  社内ツールのため十分高速。

【コレクション】
- users            : doc id = str(id)  {username,email,hashed_password,is_admin,created_at}
- credentials      : doc id = str(user_id) {trabox_*, webkit_person_id, contact_*, case_columns}
- cases            : doc id = str(id)  {user_id, pick_location, ..., contact_name(=登録者名), extras(map), created_at}
- posting_history  : doc id = str(id)  {case_id, platform, status, baggage_no, error_message, action, posted_at, updated_at}
- counters         : doc id = コレクション名 {seq: int}

ローカル開発では FIRESTORE_EMULATOR_HOST を設定してエミュレータに接続する。
"""
import os
import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_JST = timezone(timedelta(hours=9))
_client = None


def _db():
    """Firestore クライアント（遅延初期化・シングルトン）

    接続先データベースは環境変数 FIRESTORE_DATABASE で指定（未設定なら "(default)"）。
    🔴 2026-12-20: (default) DB は us-central1（米国）にあり、東京の Cloud Run から
       1クエリごとに太平洋を往復して画面表示が数秒〜数十秒かかっていたため、
       asia-northeast1（東京）に作成した名前付きDBへ移行した。本番は
       FIRESTORE_DATABASE=tokyo を Cloud Run の環境変数で指定している。
    """
    global _client
    if _client is None:
        from google.cloud import firestore
        project = os.getenv("GCP_PROJECT_ID") or os.getenv(
            "GOOGLE_CLOUD_PROJECT", "carroo-test")
        database = os.getenv("FIRESTORE_DATABASE") or "(default)"
        _client = firestore.Client(project=project, database=database)
        logger.info(f"[Store] Firestore 接続: project={project} database={database} "
                    f"emulator={os.getenv('FIRESTORE_EMULATOR_HOST', '本番')}")
    return _client


def _stream_where_in(collection: str, field: str, values: List[Any]):
    """field IN values のドキュメントをまとめて取得する（N+1 クエリ回避用）。

    Firestore の 'in' フィルタは最大30件なので30件ずつに分けて問い合わせる。
    1件ずつ where(==) を投げると件数分だけDB往復が発生し、一覧画面が極端に遅くなる。
    """
    vals = list(dict.fromkeys(values))  # 重複除去（順序維持）
    if not vals:
        return []
    col = _db().collection(collection)
    docs = []
    for i in range(0, len(vals), 30):
        docs.extend(col.where(field, "in", vals[i:i + 30]).stream())
    return docs


def _state_from_event(d: Optional[Dict[str, Any]]) -> str:
    """投稿履歴の最新イベント1件から live/deleted/working/error/none を判定する。
    get_platform_state / get_truck_platform_state / *_bulk 共通の判定ルール。"""
    if not d:
        return "none"
    if d.get("status") == "pending":
        return "working"
    if d.get("status") == "error":
        return "error"
    return "deleted" if d.get("action") == "delete" else "live"


def _latest_states_bulk(collection: str, id_field: str,
                        ids: List[int]) -> Dict[int, Dict[str, str]]:
    """複数ID分のプラットフォーム別状態をまとめて判定する（荷物・空車共通）。
    (id, platform) ごとに履歴ドキュメントIDが最大＝最新のイベントを採用する。
    戻り値: {id: {"trabox": state, "webkit": state}}"""
    ids = [int(i) for i in ids]
    latest: Dict[tuple, Dict[str, Any]] = {}
    for s in _stream_where_in(collection, id_field, ids):
        d = s.to_dict() or {}
        key = (d.get(id_field), d.get("platform"))
        if key not in latest or int(s.id) > latest[key]["_id"]:
            d["_id"] = int(s.id)
            latest[key] = d
    return {i: {"trabox": _state_from_event(latest.get((i, "trabox"))),
                "webkit": _state_from_event(latest.get((i, "webkit")))}
            for i in ids}


def _now() -> str:
    """現在時刻（JST・'YYYY-MM-DD HH:MM:SS'）。SQLite の CURRENT_TIMESTAMP 相当"""
    return datetime.now(_JST).strftime("%Y-%m-%d %H:%M:%S")


def purge_case(case_id: int) -> Dict[str, int]:
    """案件ドキュメント＋その posting_history を完全削除（テストデータ整理用）。

    ⚠️ 不可逆。掲載中(live)の案件を消しても外部掲載は消えない点に注意
    （呼び出し側で live 判定して弾くこと）。削除件数を返す。
    """
    db = _db()
    n_hist = 0
    for snap in db.collection("posting_history").where("case_id", "==", int(case_id)).stream():
        snap.reference.delete()
        n_hist += 1
    db.collection("cases").document(str(case_id)).delete()
    return {"case": 1, "history": n_hist}


def purge_truck(truck_id: int) -> Dict[str, int]:
    """空車ドキュメント＋その truck_posting_history を完全削除（不可逆）。"""
    db = _db()
    n_hist = 0
    for snap in db.collection("truck_posting_history").where("truck_id", "==", int(truck_id)).stream():
        snap.reference.delete()
        n_hist += 1
    db.collection("truck_postings").document(str(truck_id)).delete()
    return {"truck": 1, "history": n_hist}


def list_all_cases(tenant_id=None) -> List[Dict[str, Any]]:
    """全案件（管理者用。tenant_id 指定でそのテナントに限定・None=横断）。"""
    out = []
    for snap in _db().collection("cases").stream():
        d = snap.to_dict() or {}
        d["id"] = int(snap.id)
        if not _tenant_match(d, tenant_id):
            continue
        out.append(d)
    out.sort(key=lambda c: c["id"])
    return out


def list_all_trucks(tenant_id=None) -> List[Dict[str, Any]]:
    """全空車（管理者用。tenant_id 指定でそのテナントに限定・None=横断）。"""
    out = []
    for snap in _db().collection("truck_postings").stream():
        d = snap.to_dict() or {}
        d["id"] = int(snap.id)
        if not _tenant_match(d, tenant_id):
            continue
        out.append(d)
    out.sort(key=lambda c: c["id"])
    return out


def record_dead_letter(kind: str, action: str, payload: Dict[str, Any],
                       error: Any = None, retry_count: int = None) -> int:
    """リトライ上限を超えて確定失敗したタスクを dead_letter コレクションに記録。

    後から管理者が原因調査・手動再投稿できるよう、元 payload とエラーを丸ごと残す。
    """
    did = _next_id("dead_letter")
    # 投稿者本人に紐づけて、本人の画面に返せるよう user_id を保持
    user_id = (payload or {}).get("user_id")
    _db().collection("dead_letter").document(str(did)).set({
        "kind": kind, "action": action, "payload": payload,
        "user_id": int(user_id) if user_id is not None else None,
        "error": str(error) if error is not None else None,
        "retry_count": retry_count, "created_at": _now(), "resolved": False,
    })
    return did


def list_dead_letters(include_resolved: bool = False,
                      user_id: int = None) -> List[Dict[str, Any]]:
    """DLQ（確定失敗タスク）の一覧。既定は未解決のみ・新しい順。
    user_id 指定時はその投稿者の分だけ（本人向け画面用）。"""
    out = []
    for snap in _db().collection("dead_letter").stream():
        d = snap.to_dict() or {}
        d["id"] = int(snap.id)
        if not include_resolved and d.get("resolved"):
            continue
        if user_id is not None and d.get("user_id") != int(user_id):
            continue
        out.append(d)
    out.sort(key=lambda r: r["id"], reverse=True)
    return out


def get_dead_letter(did: int) -> Optional[Dict[str, Any]]:
    snap = _db().collection("dead_letter").document(str(did)).get()
    if not snap.exists:
        return None
    d = snap.to_dict() or {}
    d["id"] = int(snap.id)
    return d


def resolve_dead_letter(did: int, note: str = None) -> None:
    """DLQ項目を解決済みにする（再投稿成功／手動対応済みなど）。"""
    _db().collection("dead_letter").document(str(did)).update(
        {"resolved": True, "resolved_at": _now(), "resolve_note": note})


def count_dead_letters(user_id: int = None) -> int:
    """未解決のDLQ件数（バッジ用）。user_id 指定でその本人分のみ。
    本人分はクエリで絞り込み、コレクション全件の読み込みを避ける。"""
    n = 0
    col = _db().collection("dead_letter")
    docs = col.where("user_id", "==", int(user_id)).stream() if user_id is not None else col.stream()
    for s in docs:
        d = s.to_dict() or {}
        if d.get("resolved"):
            continue
        if user_id is not None and d.get("user_id") != int(user_id):
            continue
        n += 1
    return n


def _next_id(name: str) -> int:
    """counters コレクションでトランザクション採番（連番の整数ID）"""
    from google.cloud import firestore
    db = _db()
    ref = db.collection("counters").document(name)

    @firestore.transactional
    def _txn(txn):
        snap = ref.get(transaction=txn)
        cur = (snap.to_dict() or {}).get("seq", 0) if snap.exists else 0
        nxt = cur + 1
        txn.set(ref, {"seq": nxt})
        return nxt

    return _txn(db.transaction())


# ============ users ============

def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    snap = _db().collection("users").document(str(user_id)).get()
    if not snap.exists:
        return None
    d = snap.to_dict()
    d["id"] = int(snap.id)
    return d


def set_user_prefs(user_id: int, fields: Dict[str, Any]) -> None:
    """ユーザーの表示設定（theme・dashboard_mode 等）をユーザードキュメントに保存。
    None のフィールドは無視して既存値を維持する。"""
    clean = {k: v for k, v in fields.items() if v is not None}
    if not clean:
        return
    _db().collection("users").document(str(user_id)).set(clean, merge=True)


def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    docs = _db().collection("users").where("username", "==", username).limit(1).stream()
    for snap in docs:
        d = snap.to_dict()
        d["id"] = int(snap.id)
        return d
    return None


def user_exists(username: str, email: str) -> bool:
    col = _db().collection("users")
    if any(col.where("username", "==", username).limit(1).stream()):
        return True
    if any(col.where("email", "==", email).limit(1).stream()):
        return True
    return False


def _taken_by_other(field: str, value: str, exclude_id: int) -> bool:
    for snap in _db().collection("users").where(field, "==", value).limit(2).stream():
        if int(snap.id) != int(exclude_id):
            return True
    return False


def update_user_account(user_id: int, username: str = None, email: str = None) -> None:
    """ログイン用のユーザー名・メールを更新（重複チェックは呼び出し側）。"""
    patch = {}
    if username is not None:
        patch["username"] = username
    if email is not None:
        patch["email"] = email
    if patch:
        _db().collection("users").document(str(user_id)).update(patch)


def account_conflict(user_id: int, username: str, email: str) -> str:
    """自分以外に同じユーザー名/メールがあれば理由文字列、無ければ空。"""
    if username and _taken_by_other("username", username, user_id):
        return "そのユーザー名は既に使われています"
    if email and _taken_by_other("email", email, user_id):
        return "そのメールアドレスは既に使われています"
    return ""


def create_user(username: str, email: str, hashed_password: str,
                is_admin: bool = False, tenant_id: str = None,
                role: str = None, is_super: bool = False) -> int:
    uid = _next_id("users")
    role = role or ("owner" if is_admin else "member")
    _db().collection("users").document(str(uid)).set({
        "username": username, "email": email,
        "hashed_password": hashed_password,
        "is_admin": bool(is_admin), "role": role, "is_super": bool(is_super),
        "tenant_id": tenant_id, "created_at": _now(),
    })
    if tenant_id:
        sync_tenant_seats(tenant_id)
    return uid


def list_users(tenant_id=None) -> List[Dict[str, Any]]:
    """ユーザー一覧。tenant_id 指定でそのテナントに限定（None=全件/super）。"""
    out = []
    for snap in _db().collection("users").stream():
        d = snap.to_dict()
        d["id"] = int(snap.id)
        if tenant_id is not None and (d.get("tenant_id") or "takeuchi") != tenant_id:
            continue
        out.append(d)
    out.sort(key=lambda u: u["id"])
    return out


def delete_user(user_id: int) -> None:
    snap = _db().collection("users").document(str(user_id)).get()
    tid = (snap.to_dict() or {}).get("tenant_id") if snap.exists else None
    _db().collection("users").document(str(user_id)).delete()
    if tid:
        sync_tenant_seats(tid)


def sync_tenant_seats(tenant_id: str) -> int:
    """テナントの seats を有効ユーザー数に同期し、その値を返す（課金の基礎値）。"""
    # 実際の在籍ユーザー数（表示用「使用中」）。課金対象は seat_limit（契約シート数）で別管理。
    n = sum(1 for _ in _db().collection("users")
            .where("tenant_id", "==", tenant_id).stream())
    try:
        update_tenant(tenant_id, {"seats": n})
    except Exception as e:
        logger.warning(f"[Seats] {tenant_id} 同期失敗: {e}")
    return n


def count_tenant_users(tenant_id: str) -> int:
    return sum(1 for _ in _db().collection("users")
               .where("tenant_id", "==", tenant_id).stream())


def set_user_super(user_id: int, is_super: bool) -> None:
    """ユーザーの運営者(super)権限を付与/剥奪。"""
    _db().collection("users").document(str(user_id)).update({"is_super": bool(is_super)})


def set_user_features(user_id: int, features: Dict[str, Any]) -> None:
    """ユーザー個別の機能付与を設定（運営者専用）。feature_enabled が最優先で参照。"""
    _db().collection("users").document(str(user_id)).update({"features": features or {}})


def create_password_reset(user_id: int, token: str, ttl_minutes: int = 30) -> None:
    """パスワードリセット用のワンタイムトークンを保存（有効期限つき）。"""
    from datetime import datetime, timedelta as _td
    expires = (datetime.now(_JST) + _td(minutes=ttl_minutes)).strftime("%Y-%m-%d %H:%M:%S")
    _db().collection("password_resets").document(token).set({
        "user_id": int(user_id), "expires_at": expires, "used": False, "created_at": _now(),
    })


def consume_password_reset(token: str) -> Optional[int]:
    """トークンを検証・使用済みにし、有効なら user_id を返す（無効/期限切れ/使用済みは None）。"""
    ref = _db().collection("password_resets").document(token)
    snap = ref.get()
    if not snap.exists:
        return None
    d = snap.to_dict() or {}
    if d.get("used"):
        return None
    if d.get("expires_at") and _now() > d["expires_at"]:
        return None
    ref.update({"used": True})
    return d.get("user_id")


def set_user_password(user_id: int, hashed_password: str) -> None:
    """ハッシュ済みパスワードを更新（旧SHA-256→bcrypt 再ハッシュ移行に使用）。"""
    _db().collection("users").document(str(user_id)).update(
        {"hashed_password": hashed_password})


def count_user_cases(user_id: int) -> int:
    return sum(1 for _ in _db().collection("cases")
               .where("user_id", "==", int(user_id)).stream())


# ============ credentials（初期設定） ============

def get_credentials(user_id: int) -> Dict[str, Any]:
    snap = _db().collection("credentials").document(str(user_id)).get()
    return snap.to_dict() if snap.exists else {}


def upsert_credentials(user_id: int, fields: Dict[str, Any]) -> None:
    """指定フィールドのみ更新（None は無視して既存を維持）"""
    data = {k: v for k, v in fields.items() if v is not None}
    if not data:
        return
    _db().collection("credentials").document(str(user_id)).set(data, merge=True)


# ============ cases ============

def create_case(user_id: int, data: Dict[str, Any], group_id: int = None,
                tenant_id: str = "takeuchi") -> int:
    cid = _next_id("cases")
    doc = dict(data)
    doc["user_id"] = int(user_id)
    doc["tenant_id"] = tenant_id   # Stage 0: マルチテナント対応レディ
    if group_id is not None:
        doc["group_id"] = int(group_id)  # 複数日程一括投稿のグループ束ね
    doc["created_at"] = _now()
    _db().collection("cases").document(str(cid)).set(doc)
    return cid


def next_group_id() -> int:
    """複数日程一括投稿のグループID採番。"""
    return _next_id("case_groups")


def list_group_cases(group_id: int, user_id: int = None) -> List[Dict[str, Any]]:
    """同一グループ（複数日程）の案件一覧。"""
    col = _db().collection("cases").where("group_id", "==", int(group_id))
    rows = []
    for s in col.stream():
        d = s.to_dict()
        if user_id is not None and int(d.get("user_id")) != int(user_id):
            continue
        d["id"] = int(s.id)
        rows.append(d)
    rows.sort(key=lambda c: c.get("pickup_date", ""))
    return rows


def get_case(case_id: int, user_id: int = None) -> Optional[Dict[str, Any]]:
    snap = _db().collection("cases").document(str(case_id)).get()
    if not snap.exists:
        return None
    d = snap.to_dict()
    if user_id is not None and int(d.get("user_id")) != int(user_id):
        return None
    d["id"] = int(snap.id)
    return d


def update_case(case_id: int, user_id: int, fields: Dict[str, Any]) -> bool:
    ref = _db().collection("cases").document(str(case_id))
    snap = ref.get()
    if not snap.exists or int(snap.to_dict().get("user_id")) != int(user_id):
        return False
    ref.set(fields, merge=True)
    return True


def search_cases(is_admin: bool, user_id: int, filters: Dict[str, Any],
                 tenant_id=None) -> List[Dict[str, Any]]:
    """案件検索。user_id（管理者は全件/指定ユーザー）で取得後 Python でフィルタ。
    tenant_id 指定時はそのテナントに限定（None=横断/super）。

    filters: q_user, date_from, date_to, pick, drop, vehicle, registrant
    """
    col = _db().collection("cases")
    if is_admin:
        if filters.get("q_user"):
            docs = col.where("user_id", "==", int(filters["q_user"])).stream()
        else:
            docs = col.stream()
    else:
        docs = col.where("user_id", "==", int(user_id)).stream()

    rows = []
    for snap in docs:
        d = snap.to_dict()
        d["id"] = int(snap.id)
        if not _tenant_match(d, tenant_id):
            continue
        rows.append(d)
    # q_user は上のクエリで処理済み（一般ユーザーは従来どおり無視）なので Python 側では外す
    return filter_cases(rows, {k: v for k, v in filters.items() if k != "q_user"})


def filter_cases(rows: List[Dict[str, Any]], filters: Dict[str, Any]) -> List[Dict[str, Any]]:
    """search_cases の Python 側フィルタ＋並べ替え（登録日の新しい順）。
    取得済みの案件リストに適用できるよう切り出した（一覧画面で案件を1回だけ読むため）。
    q_user 指定時はそのユーザーの案件に限定（search_cases ではクエリで絞っていたもの）。"""
    df, dt = filters.get("date_from"), filters.get("date_to")
    pick, drop = filters.get("pick"), filters.get("drop")
    veh, reg = filters.get("vehicle"), filters.get("registrant")
    q_user = filters.get("q_user")

    def keep(c):
        if q_user and int(c.get("user_id") or 0) != int(q_user):
            return False
        pd = c.get("pickup_date") or ""
        if df and pd < df:
            return False
        if dt and pd > dt:
            return False
        if pick and not (c.get("pick_location") or "").startswith(pick):
            return False
        if drop and not (c.get("drop_location") or "").startswith(drop):
            return False
        if veh and (c.get("vehicle_type") or "") != veh:
            return False
        if reg and reg not in (c.get("contact_name") or ""):
            return False
        return True

    rows = [c for c in rows if keep(c)]
    rows.sort(key=lambda c: c.get("created_at", ""), reverse=True)
    return rows


def list_registrants(is_admin: bool, user_id: int, tenant_id=None) -> List[str]:
    """絞り込み用: 登録者名（contact_name）の一覧（重複除去）

    一般ユーザーは自分のアカウント内、管理者は自社（tenant_id）全件。
    """
    col = _db().collection("cases")
    docs = (col.stream() if is_admin
            else col.where("user_id", "==", int(user_id)).stream())
    names = set()
    for snap in docs:
        d = snap.to_dict() or {}
        if not _tenant_match(d, tenant_id):
            continue
        n = (d.get("contact_name") or "").strip()
        if n:
            names.add(n)
    return sorted(names)


# ============ posting_history（追記式イベントログ） ============

def add_posting_event(case_id: int, platform: str, action: str,
                      status: str = "pending") -> int:
    hid = _next_id("posting_history")
    _db().collection("posting_history").document(str(hid)).set({
        "case_id": int(case_id), "platform": platform, "action": action,
        "status": status, "baggage_no": None, "error_message": None,
        "posted_at": _now(), "updated_at": None,
    })
    return hid


def update_posting_result(case_id: int, platform: str, status: str,
                          baggage_no: str = None, error_message: str = None,
                          action: str = None) -> None:
    """最新の該当イベント行を結果で更新（action指定時はそのactionの最新行）"""
    col = _db().collection("posting_history")
    q = col.where("case_id", "==", int(case_id)).where("platform", "==", platform)
    if action:
        q = q.where("action", "==", action)
    rows = sorted(q.stream(), key=lambda s: int(s.id), reverse=True)
    if not rows:
        return
    ref = rows[0].reference
    patch = {"status": status, "error_message": error_message,
             "updated_at": _now()}
    if baggage_no is not None:
        patch["baggage_no"] = baggage_no
    ref.set(patch, merge=True)


def get_active_baggage_no(case_id: int, platform: str) -> str:
    """現在有効な荷物番号/伝票番号（最新の成功した register/update）"""
    col = _db().collection("posting_history")
    rows = [s.to_dict() for s in col.where("case_id", "==", int(case_id))
            .where("platform", "==", platform).where("status", "==", "success").stream()]
    rows = [r for r in rows if r.get("action") in ("register", "update") and r.get("baggage_no")]
    rows.sort(key=lambda r: r.get("posted_at", ""), reverse=True)
    return rows[0]["baggage_no"] if rows else ""


def get_platform_state(case_id: int, platform: str) -> str:
    """live/deleted/working/error/none を最新イベントから判定"""
    col = _db().collection("posting_history")
    rows = sorted(
        col.where("case_id", "==", int(case_id)).where("platform", "==", platform).stream(),
        key=lambda s: int(s.id), reverse=True)
    if not rows:
        return "none"
    d = rows[0].to_dict()
    if d.get("status") == "pending":
        return "working"
    if d.get("status") == "error":
        return "error"
    return "deleted" if d.get("action") == "delete" else "live"


def get_platform_states_bulk(case_ids: List[int]) -> Dict[int, Dict[str, str]]:
    """複数案件分の live/deleted/working/error/none をまとめて判定（一覧画面用）。
    get_platform_state を件数分ループ呼び出しすると N+1 クエリになるため、
    posting_history を Firestore の 'in' フィルタ（最大30件ずつ）でまとめて取得し、
    Python 側で最新イベントを判定する。
    戻り値: {case_id: {"trabox": state, "webkit": state}}
    """
    return _latest_states_bulk("posting_history", "case_id", case_ids)


def platform_summary_from_history(hist: List[Dict[str, Any]], platform: str) -> Dict[str, str]:
    """list_posting_history() の結果（1回の取得）から、指定プラットフォームの
    状態と現在有効な荷物番号を求める（案件管理画面用）。
    get_platform_state + get_active_baggage_no を個別に呼ぶと同じ案件の履歴を
    プラットフォームごとに何度も読むため、1回読んだ履歴を使い回す。判定ルールは両関数と同一:
      - state     : 履歴ID最大（最新）のイベントから判定
      - baggage_no: status=success かつ action が register/update で番号ありのうち posted_at 最新
    """
    rows = [h for h in hist if h.get("platform") == platform]
    latest = max(rows, key=lambda h: int(h["id"])) if rows else None
    ok = [h for h in rows if h.get("status") == "success"
          and h.get("action") in ("register", "update") and h.get("baggage_no")]
    ok.sort(key=lambda h: h.get("posted_at", ""), reverse=True)
    return {"state": _state_from_event(latest),
            "baggage_no": ok[0]["baggage_no"] if ok else ""}


def list_posting_history(case_id: int) -> List[Dict[str, Any]]:
    col = _db().collection("posting_history")
    rows = []
    for s in col.where("case_id", "==", int(case_id)).stream():
        d = s.to_dict()
        d["id"] = int(s.id)
        rows.append(d)
    rows.sort(key=lambda r: r["id"], reverse=True)
    return rows


def list_all_posting_events(limit: int = 400) -> List[Dict[str, Any]]:
    """全案件の投稿イベント（履歴ページ用。新しい順）。"""
    rows = []
    for s in _db().collection("posting_history").stream():
        d = s.to_dict() or {}
        d["id"] = int(s.id)
        rows.append(d)
    rows.sort(key=lambda r: r["id"], reverse=True)
    return rows[:limit]


def list_all_truck_events(limit: int = 400) -> List[Dict[str, Any]]:
    """全空車の投稿イベント（履歴ページ用。新しい順）。"""
    rows = []
    for s in _db().collection("truck_posting_history").stream():
        d = s.to_dict() or {}
        d["id"] = int(s.id)
        rows.append(d)
    rows.sort(key=lambda r: r["id"], reverse=True)
    return rows[:limit]


def count_posting_by_status(user_id: int, status: str) -> int:
    """ダッシュボード統計用: 自分の案件の投稿成功/失敗数"""
    case_ids = {int(s.id) for s in _db().collection("cases")
                .where("user_id", "==", int(user_id)).stream()}
    if not case_ids:
        return 0
    cnt = 0
    for s in _db().collection("posting_history").where("status", "==", status).stream():
        if s.to_dict().get("case_id") in case_ids:
            cnt += 1
    return cnt


def recent_cases(user_id: int, limit: int = 5) -> List[Dict[str, Any]]:
    rows = search_cases(False, user_id, {})
    return rows[:limit]


def ensure_seed_admin(hash_password_fn) -> None:
    """初回起動時: 管理者アカウントが無ければ作成（SQLite版の startup 相当）"""
    if not get_user_by_username("管理者"):
        create_user("管理者", "hrt_takeuchi@takeuchiunso.com",
                    hash_password_fn("12341234@"), is_admin=True)
        logger.info("[Store] 既定の管理者アカウントを作成しました")


# ============================================================
# マルチテナント（Stage 1）: tenants コレクション＋ロール
#   tenant doc: {id(str), name, plan, features(map), webkit_apikey,
#                subscription_status, seats, created_at}
# ============================================================

def get_tenant(tenant_id) -> Optional[Dict[str, Any]]:
    snap = _db().collection("tenants").document(str(tenant_id)).get()
    if not snap.exists:
        return None
    d = snap.to_dict() or {}
    d["id"] = snap.id
    return d


def list_tenants() -> List[Dict[str, Any]]:
    out = []
    for snap in _db().collection("tenants").stream():
        d = snap.to_dict() or {}
        d["id"] = snap.id
        out.append(d)
    out.sort(key=lambda t: str(t.get("created_at", "")))
    return out


def create_tenant(tenant_id: str, name: str, plan: str = "standard",
                  features: Dict[str, Any] = None) -> str:
    _db().collection("tenants").document(str(tenant_id)).set({
        "name": name, "plan": plan, "features": features or {},
        "webkit_apikey": None, "subscription_status": None,
        "seats": 0, "created_at": _now(),
    })
    return str(tenant_id)


def update_tenant(tenant_id: str, fields: Dict[str, Any]) -> None:
    _db().collection("tenants").document(str(tenant_id)).update(fields)


def ensure_stage1(default_tenant_id: str = "takeuchi") -> None:
    """Stage 1 移行を冪等に実施（起動時に呼ぶ・挙動は変えない）。

    1. 既定テナントが無ければ作成（features は空＝env フォールバックのまま）。
    2. 全ユーザーに tenant_id / role / is_super をバックフィル。
       - tenant_id 未設定 → default_tenant_id
       - role 未設定 → is_admin なら owner、他は member
       - is_super 未設定 → is_admin（現管理者＝運営者として将来の /ops へ）
    """
    if not get_tenant(default_tenant_id):
        create_tenant(default_tenant_id, "竹内運送")
        logger.info(f"[Stage1] 既定テナント {default_tenant_id} を作成")
    col = _db().collection("users")
    n = 0
    for snap in col.stream():
        d = snap.to_dict() or {}
        patch = {}
        if not d.get("tenant_id"):
            patch["tenant_id"] = default_tenant_id
        if not d.get("role"):
            patch["role"] = "owner" if d.get("is_admin") else "member"
        if d.get("is_super") is None:
            patch["is_super"] = bool(d.get("is_admin"))
        if patch:
            snap.reference.update(patch)
            n += 1
    if n:
        logger.info(f"[Stage1] users バックフィル {n} 件")
    # 既存レコード(cases/trucks/schedules)の tenant_id 欠損を既定テナントで補完
    for coll in ("cases", "truck_postings", "truck_schedules"):
        m = 0
        try:
            for snap in _db().collection(coll).stream():
                if not (snap.to_dict() or {}).get("tenant_id"):
                    snap.reference.update({"tenant_id": default_tenant_id})
                    m += 1
            if m:
                logger.info(f"[Stage1] {coll} tenant_id 補完 {m} 件")
        except Exception as e:
            logger.warning(f"[Stage1] {coll} 補完スキップ: {e}")
    # 既定テナントの seats を有効ユーザー数に同期（課金の基礎値）
    try:
        seats = sum(1 for _ in col.where("tenant_id", "==", default_tenant_id).stream())
        update_tenant(default_tenant_id, {"seats": seats})
    except Exception as e:
        logger.warning(f"[Stage1] seats 同期スキップ: {e}")


def _tenant_match(doc: Dict[str, Any], tenant_id, default_tenant_id: str = "takeuchi") -> bool:
    """レコードが指定テナントに属するか。tenant_id が None(=super/横断) なら常に True。
    レコードの tenant_id 欠損は既定テナント扱い。"""
    if tenant_id is None:
        return True
    return (doc.get("tenant_id") or default_tenant_id) == tenant_id


# ============================================================
# 空車（トラック空き）: 荷物と完全分離した並行データ層
#   コレクション: truck_postings（1回分の空車）/ truck_posting_history（投稿履歴）
#   ID は counters の "truck_postings" で採番（荷物 cases とは別系列）
# ============================================================

def create_truck(user_id: int, data: Dict[str, Any], tenant_id: str = "takeuchi") -> int:
    tid = _next_id("truck_postings")
    doc = dict(data)
    doc["user_id"] = int(user_id)
    doc["tenant_id"] = tenant_id   # Stage 0: マルチテナント対応レディ
    doc["created_at"] = _now()
    _db().collection("truck_postings").document(str(tid)).set(doc)
    return tid


def get_truck(truck_id: int, user_id: int = None) -> Optional[Dict[str, Any]]:
    snap = _db().collection("truck_postings").document(str(truck_id)).get()
    if not snap.exists:
        return None
    d = snap.to_dict()
    if user_id is not None and int(d.get("user_id")) != int(user_id):
        return None
    d["id"] = int(snap.id)
    return d


def update_truck_doc(truck_id: int, user_id: int, fields: Dict[str, Any]) -> bool:
    ref = _db().collection("truck_postings").document(str(truck_id))
    snap = ref.get()
    if not snap.exists or int(snap.to_dict().get("user_id")) != int(user_id):
        return False
    ref.set(fields, merge=True)
    return True


def list_trucks_by_schedule(schedule_id: int) -> List[Dict[str, Any]]:
    """定期ルールから生成された空車の一覧（掲載取り下げ用）。"""
    out = []
    for snap in (_db().collection("truck_postings")
                 .where("schedule_id", "==", int(schedule_id)).stream()):
        d = snap.to_dict() or {}
        d["id"] = int(snap.id)
        out.append(d)
    return out


def search_trucks(is_admin: bool, user_id: int, filters: Dict[str, Any],
                  tenant_id=None) -> List[Dict[str, Any]]:
    """空車検索。荷物 search_cases と同様に user_id で取得後 Python でフィルタ。
    tenant_id 指定時はそのテナントに限定（None=横断/super）。
    filters: q_user, date_from, date_to, vacant, dest, vehicle, registrant"""
    col = _db().collection("truck_postings")
    if is_admin:
        docs = (col.where("user_id", "==", int(filters["q_user"])).stream()
                if filters.get("q_user") else col.stream())
    else:
        docs = col.where("user_id", "==", int(user_id)).stream()
    rows = []
    for snap in docs:
        d = snap.to_dict()
        d["id"] = int(snap.id)
        if not _tenant_match(d, tenant_id):
            continue
        rows.append(d)
    df, dt = filters.get("date_from"), filters.get("date_to")
    vac, dst = filters.get("vacant"), filters.get("dest")
    veh, reg = filters.get("vehicle"), filters.get("registrant")

    def keep(c):
        vd = c.get("vacant_date") or ""
        if df and vd < df:
            return False
        if dt and vd > dt:
            return False
        if vac and not (c.get("vacant_pref") or "").startswith(vac):
            return False
        if dst and not (c.get("dest_pref") or "").startswith(dst):
            return False
        if veh and (c.get("vehicle_type") or "") != veh:
            return False
        if reg and reg not in (c.get("contact_name") or ""):
            return False
        return True

    rows = [c for c in rows if keep(c)]
    rows.sort(key=lambda c: c.get("created_at", ""), reverse=True)
    return rows


def add_truck_event(truck_id: int, platform: str, action: str,
                    status: str = "pending") -> int:
    hid = _next_id("truck_posting_history")
    _db().collection("truck_posting_history").document(str(hid)).set({
        "truck_id": int(truck_id), "platform": platform, "action": action,
        "status": status, "baggage_no": None, "error_message": None,
        "posted_at": _now(), "updated_at": None,
    })
    return hid


def update_truck_result(truck_id: int, platform: str, status: str,
                        baggage_no: str = None, error_message: str = None,
                        action: str = None) -> None:
    col = _db().collection("truck_posting_history")
    q = col.where("truck_id", "==", int(truck_id)).where("platform", "==", platform)
    if action:
        q = q.where("action", "==", action)
    rows = sorted(q.stream(), key=lambda s: int(s.id), reverse=True)
    if not rows:
        return
    patch = {"status": status, "error_message": error_message, "updated_at": _now()}
    if baggage_no is not None:
        patch["baggage_no"] = baggage_no
    rows[0].reference.set(patch, merge=True)


def get_truck_active_baggage_no(truck_id: int, platform: str) -> str:
    col = _db().collection("truck_posting_history")
    rows = [s.to_dict() for s in col.where("truck_id", "==", int(truck_id))
            .where("platform", "==", platform).where("status", "==", "success").stream()]
    rows = [r for r in rows if r.get("action") in ("register", "update") and r.get("baggage_no")]
    rows.sort(key=lambda r: r.get("posted_at", ""), reverse=True)
    return rows[0]["baggage_no"] if rows else ""


def get_truck_platform_state(truck_id: int, platform: str) -> str:
    col = _db().collection("truck_posting_history")
    rows = sorted(
        col.where("truck_id", "==", int(truck_id)).where("platform", "==", platform).stream(),
        key=lambda s: int(s.id), reverse=True)
    if not rows:
        return "none"
    d = rows[0].to_dict()
    if d.get("status") == "pending":
        return "working"
    if d.get("status") == "error":
        return "error"
    return "deleted" if d.get("action") == "delete" else "live"


def get_truck_platform_states_bulk(truck_ids: List[int]) -> Dict[int, Dict[str, str]]:
    """複数空車分の状態をまとめて判定（空車一覧・ダッシュボード・定期登録一覧用）。
    get_truck_platform_state を台数×2回ループすると一覧表示だけで100回超の
    DB往復になっていたため、'in' フィルタでまとめて取得する。判定ルールは同一。
    戻り値: {truck_id: {"trabox": state, "webkit": state}}"""
    return _latest_states_bulk("truck_posting_history", "truck_id", truck_ids)


def list_truck_history(truck_id: int) -> List[Dict[str, Any]]:
    col = _db().collection("truck_posting_history")
    rows = []
    for s in col.where("truck_id", "==", int(truck_id)).stream():
        d = s.to_dict()
        d["id"] = int(s.id)
        rows.append(d)
    rows.sort(key=lambda r: r["id"], reverse=True)
    return rows


# ============================================================
# 繰り返しルール（truck_schedules）＋ マテリアライズ重複防止
#   Phase 2。Stage 0 として tenant_id を全書き込みに保持する。
# ============================================================

def create_schedule(user_id: int, data: Dict[str, Any], tenant_id: str = "takeuchi") -> int:
    sid = _next_id("truck_schedules")
    doc = dict(data)
    doc["user_id"] = int(user_id)
    doc["tenant_id"] = tenant_id
    doc["status"] = data.get("status", "active")
    doc["created_at"] = _now()
    _db().collection("truck_schedules").document(str(sid)).set(doc)
    return sid


def get_schedule(schedule_id: int, user_id: int = None) -> Optional[Dict[str, Any]]:
    snap = _db().collection("truck_schedules").document(str(schedule_id)).get()
    if not snap.exists:
        return None
    d = snap.to_dict()
    if user_id is not None and int(d.get("user_id")) != int(user_id):
        return None
    d["id"] = int(snap.id)
    return d


def update_schedule(schedule_id: int, user_id: int, fields: Dict[str, Any]) -> bool:
    ref = _db().collection("truck_schedules").document(str(schedule_id))
    snap = ref.get()
    if not snap.exists or int(snap.to_dict().get("user_id")) != int(user_id):
        return False
    ref.set(fields, merge=True)
    return True


def delete_schedule(schedule_id: int, user_id: int) -> bool:
    ref = _db().collection("truck_schedules").document(str(schedule_id))
    snap = ref.get()
    if not snap.exists or int(snap.to_dict().get("user_id")) != int(user_id):
        return False
    ref.delete()
    return True


def list_schedules(is_admin: bool, user_id: int, tenant_id=None) -> List[Dict[str, Any]]:
    col = _db().collection("truck_schedules")
    docs = col.stream() if is_admin else col.where("user_id", "==", int(user_id)).stream()
    rows = []
    for s in docs:
        d = s.to_dict()
        d["id"] = int(s.id)
        if not _tenant_match(d, tenant_id):
            continue
        rows.append(d)
    rows.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    return rows


def list_active_schedules(tenant_id: str = None) -> List[Dict[str, Any]]:
    """マテリアライズ対象＝status==active のルール（任意で tenant で絞る）。"""
    col = _db().collection("truck_schedules").where("status", "==", "active")
    if tenant_id:
        col = col.where("tenant_id", "==", tenant_id)
    rows = []
    for s in col.stream():
        d = s.to_dict()
        d["id"] = int(s.id)
        rows.append(d)
    return rows


def mark_materialized(schedule_id: int, vacant_date: str) -> bool:
    """(schedule_id, vacant_date) を「生成済み」として記録。
    まだ未生成なら True（今回生成すべき）、既に生成済みなら False を返す。
    doc id を一意キーにし、存在チェック→作成で冪等にする（日次・単一実行前提）。"""
    doc_id = f"{schedule_id}_{vacant_date}"
    ref = _db().collection("schedule_materialized").document(doc_id)
    if ref.get().exists:
        return False
    ref.set({"schedule_id": int(schedule_id), "vacant_date": vacant_date,
             "created_at": _now()})
    return True


# ============================================================
# 成約マーク（手動）＋ ダッシュボード統計
# ============================================================

def set_contract_status(case_id: int, user_id: int, contract_status: str) -> bool:
    """案件の成約状況を記録（手動マーク）。'成約' / '不成立' / '' (未決に戻す)。"""
    ref = _db().collection("cases").document(str(case_id))
    snap = ref.get()
    if not snap.exists or int(snap.to_dict().get("user_id")) != int(user_id):
        return False
    ref.set({"contract_status": contract_status or None,
             "contract_updated_at": _now()}, merge=True)
    return True


def _live_case_ids(case_ids: set, states: Dict[int, Dict[str, str]] = None) -> set:
    """現在「掲載中」の case_id 集合。各 (case_id, platform) の最新イベントが
    register/update の success（= _state_from_event で "live"）なら掲載中とみなす。
    以前は posting_history を全件走査していた（履歴は増え続けるため年々遅くなる）。
    対象案件分だけ 'in' フィルタで取得する get_platform_states_bulk に置き換えた。
    states に取得済みの結果を渡せば DB を読まない。"""
    if not case_ids:
        return set()
    if states is None:
        states = get_platform_states_bulk(list(case_ids))
    return {cid for cid in case_ids
            if "live" in (states.get(cid) or {}).values()}


def dashboard_stats(is_admin: bool, user_id: int,
                    date_from: str = None, date_to: str = None,
                    tenant_id=None, cases: List[Dict[str, Any]] = None,
                    states: Dict[int, Dict[str, str]] = None) -> Dict[str, Any]:
    """ダッシュボード統計。date_from/date_to（YYYY-MM-DD）で登録日を期間フィルタ。
    掲載中件数(live)は期間に関係ない現在スナップショット（未成約で掲載継続中）。
    cases / states に取得済みの値を渡すと再取得しない（ダッシュボードで
    同じ案件一覧・掲載状態を何度も読まないため）。"""
    if cases is None:
        cases = search_cases(is_admin, user_id, {}, tenant_id=tenant_id)

    def _in_period(c):
        d = (c.get("created_at", "") or "")[:10]
        if date_from and d < date_from:
            return False
        if date_to and d > date_to:
            return False
        return True

    period_cases = [c for c in cases if _in_period(c)]
    total = len(period_cases)
    contracted = sum(1 for c in period_cases if c.get("contract_status") == "成約")
    failed = sum(1 for c in period_cases if c.get("contract_status") == "不成立")
    pending = total - contracted - failed
    rate = round(contracted / total * 100) if total else 0

    # 掲載中（現在スナップショット）: 掲載継続中かつ未成約/未不成立
    all_ids = {int(c["id"]) for c in cases}
    live_ids = _live_case_ids(all_ids, states)
    by_id = {int(c["id"]): c for c in cases}
    live = sum(1 for cid in live_ids
               if by_id.get(cid, {}).get("contract_status") not in ("成約", "不成立"))

    return {"total": total, "contracted": contracted, "failed": failed,
            "pending": pending, "rate": rate, "live": live}


def webkit_slip_to_case() -> Dict[str, int]:
    """WebKit登録成功イベントから {伝票番号(slipno): case_id} を作る（成約同期用）。"""
    col = _db().collection("posting_history")
    out = {}
    for s in col.where("platform", "==", "webkit").where("status", "==", "success").stream():
        d = s.to_dict()
        if d.get("action") in ("register", "update") and d.get("baggage_no"):
            out[str(d["baggage_no"]).strip()] = int(d["case_id"])
    return out


def set_contract_status_system(case_id: int, contract_status: str,
                               only_if_pending: bool = True) -> bool:
    """システム（自動同期）から成約状況を更新。only_if_pending=True の場合、
    既に手動/自動で成約・不成立が入っている案件は上書きしない（手動優先）。"""
    ref = _db().collection("cases").document(str(case_id))
    snap = ref.get()
    if not snap.exists:
        return False
    cur = snap.to_dict().get("contract_status")
    if only_if_pending and cur in ("成約", "不成立"):
        return False
    ref.set({"contract_status": contract_status or None,
             "contract_updated_at": _now(),
             "contract_source": "webkit"}, merge=True)
    return True
