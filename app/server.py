"""NUMA 准入演练台 Flask 应用。

路由：
  GET  /                        演练网页
  GET  /api/health              健康检查（Docker healthcheck 用）
  GET  /api/state               全量状态：两区余量/资源 owner、订单、回执、台账
  POST /api/reset               重置为样例节点；可带 {"zones": [...]} 自定义两区配置
  POST /api/orders              提交 Pod 申请 {cores, hugepages, vf, policy, hold_receipt}
  POST /api/receipts/<rid>/release   放行扣住的回执
  POST /api/receipts/<rid>/reject     拒绝扣住的回执

状态保存在单个引擎实例的内存中，因此容器必须只跑 1 个 gunicorn worker
（compose/Dockerfile 已固定 -w 1，多线程处理并发请求）。
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from .numa_engine import (
    ConflictError,
    NotFoundError,
    NumaDrillEngine,
    RoundMismatchError,
    ValidationError,
)

app = Flask(__name__)
engine = NumaDrillEngine()


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify(ok=True, service="numa-admission-drill")


@app.get("/api/state")
def get_state():
    return jsonify(engine.snapshot())


@app.post("/api/reset")
def reset_node():
    data = request.get_json(silent=True)
    config = None
    if isinstance(data, dict):
        config = data.get("zones")
    elif isinstance(data, list):
        config = data
    try:
        engine.reset(config)
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, state=engine.snapshot())


@app.post("/api/orders")
def create_order():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="请求体必须是 JSON 对象"), 400
    try:
        order = engine.submit_order(
            cores=data.get("cores", 0),
            hugepages=data.get("hugepages", 0),
            vf=1 if data.get("vf") else 0,
            policy=data.get("policy", "reserve_first"),
            hold_receipt=bool(data.get("hold_receipt", False)),
        )
    except ValidationError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, order=order), 201


@app.post("/api/receipts/<receipt_id>/release")
def release_receipt(receipt_id: str):
    return _resolve(receipt_id, "release")


@app.post("/api/receipts/<receipt_id>/reject")
def reject_receipt(receipt_id: str):
    return _resolve(receipt_id, "reject")


def _resolve(receipt_id: str, action: str):
    # 可选 round：前端/演练脚本提交操作时所见的节点轮次。节点在操作前后被重置
    # 时，旧轮回执已失效，返回 409 提示核对已中断、需要重跑，而不是拿新轮同号
    # 单补齐。老客户端不带 round 时不拦截，仍由引擎保证回包时点一致。
    data = request.get_json(silent=True)
    expected_round = None
    if isinstance(data, dict) and data.get("round") is not None:
        try:
            expected_round = int(data.get("round"))
        except (TypeError, ValueError):
            return jsonify(ok=False, error_code="bad_round",
                           error=f"round 必须是整数，收到：{data.get('round')!r}"), 400
    try:
        result = engine.resolve_receipt_with_snapshot(
            receipt_id, action, expected_round=expected_round)
    except RoundMismatchError as exc:
        return jsonify(ok=False, error_code="round_mismatch",
                       error=str(exc), current_round=engine.snapshot()["round"]), 409
    except NotFoundError as exc:
        return jsonify(ok=False, error_code="not_found", error=str(exc)), 404
    except ConflictError as exc:
        return jsonify(ok=False, error_code="conflict", error=str(exc)), 409
    except ValidationError as exc:
        return jsonify(ok=False, error_code="bad_request", error=str(exc)), 400
    # 成功回包字段保持兼容：ok/order/receipt/state 原样保留，另加 round 戳记；
    # state 与 order/receipt 在引擎同一把锁内取齐，对应本次办结的同一时点。
    return jsonify(ok=True, round=result["round"],
                   order=result["order"], receipt=result["receipt"],
                   state=result["state"])


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    # threaded=True：扣回执只是内存状态，请求线程不会被挂起，其他申请照常处理。
    app.run(host=host, port=port, threaded=True, debug=False)
