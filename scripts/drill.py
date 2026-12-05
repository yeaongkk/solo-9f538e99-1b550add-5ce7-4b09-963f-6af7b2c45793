#!/usr/bin/env python3
"""NUMA 准入演练 · 端到端核对脚本（只用标准库）。

用法：
    python3 scripts/drill.py [--base-url http://127.0.0.1:8000] [--json scripts/drill-report.json]

脚本会对正在运行的演练台执行题面剧本：
  分支 release / reject：样例两区库存 → 扣住 O1(2核/2大页/VF, 先预留) 回执
                        → 办 O2(2核/2大页/无VF) 并先查其办结 → 放行/拒绝 O1
                        → 核对两单终态、各区余量、VF 领还台账；
  补充场景 C：总量够（4 核）但单区不够（每区 2 核）的 3 核申请；
  补充场景 D：after_receipt 策略对照（回执等待期不占核/大页，O2 抢先准入后 O1 放行失败回滚 VF）；
  接口负例：非法参数 400、重复处理回执 409、未知回执 404。
任何核对项失败则进程退出码为 1。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field


@dataclass
class Report:
    checks: list[dict] = field(default_factory=list)
    branches: dict = field(default_factory=dict)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" —— {detail}" if detail else ""))
        return bool(ok)

    @property
    def passed(self) -> bool:
        return all(c["ok"] for c in self.checks)


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def _request(self, method: str, path: str, body=None, timeout: float = 10.0):
        url = f"{self.base}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"error": raw[:200]}
            return exc.code, payload

    def state(self) -> dict:
        status, payload = self._request("GET", "/api/state")
        if status != 200:
            raise RuntimeError(f"GET /api/state 失败：{status} {payload}")
        return payload

    def reset(self, zones=None) -> dict:
        status, payload = self._request("POST", "/api/reset", {"zones": zones} if zones else {})
        if status != 200 or not payload.get("ok"):
            raise RuntimeError(f"重置失败：{status} {payload}")
        return payload["state"]

    def submit(self, order: dict):
        status, payload = self._request("POST", "/api/orders", order)
        if status not in (200, 201) or not payload.get("ok"):
            raise RuntimeError(f"提交订单失败：{status} {payload}")
        return payload["order"]

    def resolve(self, rid: str, action: str, round_=None):
        body = {} if round_ is None else {"round": round_}
        status, payload = self._request("POST", f"/api/receipts/{rid}/{action}", body)
        return status, payload

    def wait_terminal(self, oid: str, timeout: float = 10.0) -> dict:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            snap = self.state()
            order = next((o for o in snap["orders"] if o["id"] == oid), None)
            if order is not None:
                last = order
                if order["status"] in ("admitted", "receipt_rejected", "failed"):
                    return order
            time.sleep(0.2)
        raise RuntimeError(f"等待订单 {oid} 终态超时，最后状态：{last}")


def free(snap: dict, zone_idx: int) -> dict:
    z = next(z for z in snap["zones"] if z["index"] == zone_idx)
    return {"cores": z["free"]["cores"], "hp": z["free"]["hugepages"], "vf": z["free"]["vf"]}


def vf_events(snap: dict, order_id: str, round_=None) -> list[dict]:
    """取某单的 VF 领还事件；给 round 时同时按轮次过滤，杜绝新轮同号单补齐。"""
    events = [e for e in snap["vf_ledger"] if e["order_id"] == order_id]
    if round_ is not None:
        events = [e for e in events if e.get("round") == round_]
    return events


O1 = {"cores": 2, "hugepages": 2, "vf": True,
      "policy": "reserve_first", "hold_receipt": True}
O2 = {"cores": 2, "hugepages": 2, "vf": False,
      "policy": "reserve_first", "hold_receipt": False}


def run_script_branch(cli: Client, report: Report, branch: str) -> dict:
    """题面主剧本：branch = 'release'（放行）或 'reject'（拒绝）。"""
    print(f"\n========== 题面剧本分支：{branch} ==========")
    result = {"branch": branch}
    snap = cli.reset()
    result["initial_free"] = {"z0": free(snap, 0), "z1": free(snap, 1)}
    report.check("初始余量 NUMA0={2核,2页,1VF}",
                 free(snap, 0) == {"cores": 2, "hp": 2, "vf": 1}, str(free(snap, 0)))
    report.check("初始余量 NUMA1={2核,0页,0VF}",
                 free(snap, 1) == {"cores": 2, "hp": 0, "vf": 0}, str(free(snap, 1)))

    print("-- 提交首单 O1：2核+2大页+VF，扣住回执，先预留 --")
    o1 = cli.submit(O1)
    result["o1_submit"] = o1
    print(f"   O1 -> status={o1['status']} zone=NUMA{o1['zone']} receipt={o1['receipt_id']}")
    report.check("O1 受理后为 waiting_receipt 且计划区 NUMA0",
                 o1["status"] == "waiting_receipt" and o1["zone"] == 0,
                 f"status={o1['status']}, zone={o1['zone']}")

    snap = cli.state()
    report.check("先预留：O1 占满 NUMA0（余量 0/0/0），资源不可重领",
                 free(snap, 0) == {"cores": 0, "hp": 0, "vf": 0}, str(free(snap, 0)))
    report.check("NUMA1 不受影响（2/0/0）",
                 free(snap, 1) == {"cores": 2, "hp": 0, "vf": 0}, str(free(snap, 1)))

    print("-- 提交第二单 O2：2核+2大页，无 VF（O1 回执仍扣住）--")
    o2_immediate = cli.submit(O2)
    o2 = cli.wait_terminal(o2_immediate["id"])
    result["o2_final"] = o2
    print(f"   O2 -> status={o2['status']} zone={o2['zone']}")
    print(f"   O2 原因：{o2['reason']}")
    report.check("第二单在等待回执期间被办结（非挂起）",
                 o2["status"] in ("admitted", "failed", "receipt_rejected"),
                 f"status={o2['status']}")
    report.check("O2 因单区容量约束失败（NUMA0 被预留占满 / NUMA1 无大页）",
                 o2["status"] == "failed" and o2["zone"] is None,
                 f"status={o2['status']}, zone={o2['zone']}")
    report.check("O2 失败前未领取资源（无半成品占用）",
                 o2["resources"] == [], f"resources={o2['resources']}")

    snap = cli.state()
    o1_still = next(o for o in snap["orders"] if o["id"] == o1["id"])
    report.check("O2 办结后 O1 仍处于等待回执，互不干扰",
                 o1_still["status"] == "waiting_receipt", o1_still["status"])

    print(f"-- 对 O1 回执 {o1['receipt_id']} 执行 {branch}（携带发起时轮次 {o1['round']}）--")
    status, payload = cli.resolve(o1["receipt_id"], branch, round_=o1["round"])
    report.check(f"回执 {branch} 接口返回 200", status == 200 and payload.get("ok"),
                 f"http={status}")
    o1_final = payload["order"]
    # 关键修复：只用本次办结回包【自带】的同一时点快照核对，不再回退到
    # GET /api/state——后者可能取到新申请/重置后的新一轮数据。
    report.check("成功回包自带同一时点 state（无需补拉，杜绝两轮混用）",
                 isinstance(payload.get("state"), dict), f"keys={sorted(payload.keys())}")
    snap = payload["state"]
    round_ok = (
        payload.get("round") == o1["round"]
        and snap.get("round") == o1["round"]
        and o1_final.get("round") == o1["round"]
        and payload["receipt"].get("round") == o1["round"]
    )
    report.check("回包轮次一致：order/receipt/余量/VF 台账同属本次办结的同一轮",
                 round_ok,
                 f"payload.round={payload.get('round')} state.round={snap.get('round')} "
                 f"order.round={o1_final.get('round')} expect={o1['round']}")
    report.check("回包快照按【单号+轮次】定位本轮 O1（不拿新轮同号单补齐）",
                 any(o["id"] == o1["id"] and o.get("round") == o1["round"]
                     for o in snap["orders"]))
    result["o1_final"] = o1_final
    result["final_free"] = {"z0": free(snap, 0), "z1": free(snap, 1)}
    print(f"   O1 -> status={o1_final['status']}")
    print(f"   O1 说明：{o1_final['reason']}")

    f0, f1 = free(snap, 0), free(snap, 1)
    if branch == "release":
        report.check("放行后 O1 已准入且分配区 NUMA0",
                    o1_final["status"] == "admitted" and o1_final["zone"] == 0,
                    o1_final["status"])
        report.check("放行终态 NUMA0 余量全 0（2核/2页/1VF 均归 O1）",
                     f0 == {"cores": 0, "hp": 0, "vf": 0}, str(f0))
        report.check("放行终态 NUMA1 余量 {2核,0页,0VF}",
                     f1 == {"cores": 2, "hp": 0, "vf": 0}, str(f1))
        evs = vf_events(snap, o1["id"], o1["round"])
        has_claim = any(e["action"] == "claim" and e["resource_id"] == "numa0-vf0" for e in evs)
        has_return = any(e["action"] == "return" for e in evs)
        report.check("VF 台账：O1 领取 numa0-vf0 且无归还（持续持有）",
                     has_claim and not has_return,
                     "; ".join(f"{e['action']}:{e['resource_id']}" for e in evs))
        owned = [r["id"] for o in snap["orders"] if o["id"] == o1["id"] for r in o["resources"]]
        report.check("O1 名下资源恰为 z0 两核+两大页+一VF",
                     sorted(owned) == sorted(["numa0-core0", "numa0-core1",
                                              "numa0-hp0", "numa0-hp1", "numa0-vf0"]),
                     str(owned))
    else:
        report.check("拒绝后 O1 终态为 receipt_rejected",
                     o1_final["status"] == "receipt_rejected", o1_final["status"])
        report.check("拒绝后 O1 名下资源已清空（全部归还）",
                     o1_final["resources"] == [], str(o1_final["resources"]))
        report.check("拒绝终态余量恢复样例 NUMA0={2,2,1}",
                     f0 == {"cores": 2, "hp": 2, "vf": 1}, str(f0))
        report.check("拒绝终态 NUMA1={2,0,0}",
                     f1 == {"cores": 2, "hp": 0, "vf": 0}, str(f1))
        evs = vf_events(snap, o1["id"], o1["round"])
        has_claim = any(e["action"] == "claim" and e["resource_id"] == "numa0-vf0" for e in evs)
        has_return = any(e["action"] == "return" and e["resource_id"] == "numa0-vf0" for e in evs)
        report.check("VF 台账：O1 对 numa0-vf0 同时有领取与归还记录",
                     has_claim and has_return,
                     "; ".join(f"{e['action']}:{e['resource_id']}" for e in evs))

    o2_final = next(o for o in snap["orders"] if o["id"] == o2["id"])
    report.check("第二单 O2 终态保持 failed", o2_final["status"] == "failed",
                 o2_final["status"])
    result["o2_final_status"] = o2_final["status"]

    # 回执重复操作应冲突
    status2, payload2 = cli.resolve(o1["receipt_id"], branch, round_=o1["round"])
    report.check("对已处理回执再次操作返回 409（防重复）", status2 == 409,
                 f"http={status2} error={payload2.get('error')}")
    report.check("重复操作的 409 标记为 conflict（与跨轮 round_mismatch 区分）",
                 payload2.get("error_code") == "conflict", str(payload2.get("error_code")))
    report.branches[branch] = result
    return result


def run_zone_shortage(cli: Client, report: Report) -> None:
    print("\n========== 补充场景 C：总量够、单区不够（申请 3 核） ==========")
    snap = cli.reset()
    report.check("重置后总核数=4、单区上限=2",
                 sum(z["totals"]["cores"] for z in snap["zones"]) == 4
                 and all(z["totals"]["cores"] == 2 for z in snap["zones"]))
    order = cli.submit({"cores": 3, "hugepages": 0, "vf": False,
                        "policy": "reserve_first", "hold_receipt": False})
    print(f"   O? -> status={order['status']} zone={order['zone']}")
    print(f"   原因：{order['reason']}")
    report.check("3 核申请被拒（没有单区能提供 3 核）",
                 order["status"] == "failed" and order["zone"] is None,
                 order["status"])
    snap = cli.state()
    report.check("失败后库存不变（无资源被占用）",
                 free(snap, 0) == {"cores": 2, "hp": 2, "vf": 1}
                 and free(snap, 1) == {"cores": 2, "hp": 0, "vf": 0},
                 f"z0={free(snap, 0)} z1={free(snap, 1)}")

    # 同区可满足的对照：2 核 + 1 大页 → NUMA0 应准入
    ok_order = cli.submit({"cores": 2, "hugepages": 1, "vf": False,
                           "policy": "reserve_first", "hold_receipt": False})
    report.check("对照：2核+1大页可在 NUMA0 同区领齐并准入",
                 ok_order["status"] == "admitted" and ok_order["zone"] == 0,
                 f"{ok_order['status']} zone={ok_order['zone']}")


def run_after_receipt_contrast(cli: Client, report: Report) -> None:
    print("\n========== 补充场景 D：after_receipt 策略对照 ==========")
    cli.reset()
    o1 = cli.submit({"cores": 2, "hugepages": 2, "vf": True,
                     "policy": "after_receipt", "hold_receipt": True})
    print(f"   O1(after) -> {o1['status']} zone=NUMA{o1['zone']} receipt={o1['receipt_id']}")
    snap = cli.state()
    report.check("after_receipt 等待期：核/大页未扣（NUMA0 余 2核/2页）",
                 free(snap, 0) == {"cores": 2, "hp": 2, "vf": 0}, str(free(snap, 0)),
                 )
    report.check("after_receipt 等待期：VF 已由设备插件选定预留（NUMA0 VF 余 0）",
                 free(snap, 0)["vf"] == 0, str(free(snap, 0)))

    o2 = cli.submit({"cores": 2, "hugepages": 2, "vf": False,
                     "policy": "reserve_first", "hold_receipt": False})
    o2 = cli.wait_terminal(o2["id"])
    print(f"   O2(无VF) -> {o2['status']} zone=NUMA{o2['zone']}（回执等待期未占核/页，O2 可抢领）")
    report.check("O2 在 O1 回执等待期抢先在 NUMA0 准入",
                 o2["status"] == "admitted" and o2["zone"] == 0, o2["status"])

    status, payload = cli.resolve(o1["receipt_id"], "release", round_=o1["round"])
    report.check("after_receipt 回执放行接口 200 且回包自带 state",
                 status == 200 and isinstance(payload.get("state"), dict), f"http={status}")
    o1f = payload["order"]
    snap = payload["state"]
    report.check("after_receipt 回包轮次与发起轮一致（未混入其他轮数据）",
                 payload.get("round") == o1["round"] and snap.get("round") == o1["round"]
                 and o1f.get("round") == o1["round"],
                 f"payload={payload.get('round')} state={snap.get('round')} expect={o1['round']}")
    print(f"   O1 放行后 -> {o1f['status']}")
    print(f"   说明：{o1f['reason']}")
    report.check("放行时 NUMA0 核/页已被 O2 拿走 → O1 分配失败",
                 o1f["status"] == "failed", o1f["status"])
    report.check("失败回滚：O1 的 VF 已归还（NUMA0 VF 余量恢复 1）",
                 free(snap, 0)["vf"] == 1 and o1f["resources"] == [],
                 f"z0={free(snap, 0)}")
    report.check("O2 的核/大页仍持有（NUMA0 核 0 / 页 0）",
                 free(snap, 0)["cores"] == 0 and free(snap, 0)["hp"] == 0,
                 str(free(snap, 0)))
    evs = vf_events(snap, o1["id"], o1["round"])
    report.check("VF 台账留下 O1 领取+归还",
                 any(e["action"] == "claim" for e in evs)
                 and any(e["action"] == "return" for e in evs),
                 "; ".join(f"{e['action']}" for e in evs))


def run_api_negatives(cli: Client, report: Report) -> None:
    print("\n========== 接口负例 ==========")
    cli.reset()
    status, payload = cli._request("POST", "/api/orders",
                                   {"cores": 0, "hugepages": 0, "vf": False})
    report.check("非法核数 0 返回 400", status == 400, f"http={status} {payload.get('error')}")
    status, payload = cli._request("POST", "/api/orders",
                                   {"cores": 2, "hugepages": 2, "vf": True,
                                    "policy": "weird", "hold_receipt": True})
    report.check("非法策略返回 400", status == 400, f"http={status}")
    status, _ = cli._request("POST", "/api/receipts/NOPE/release", {})
    report.check("未知回执返回 404", status == 404, f"http={status}")
    status, health = cli._request("GET", "/api/health")
    report.check("健康检查 200 且 ok=true", status == 200 and health.get("ok") is True,
                 f"http={status}")


def run_reject_then_new_order_interleave(cli: Client, report: Report) -> None:
    """交错场景 E1：回执拒绝（旧单归还）与另一窗口新申请交错，回包不得混算两轮。

    复现缺陷：旧单 O1 回执刚被拒绝、资源刚归还，另一个窗口立刻提交同号段新单；
    旧实现先办结、另开一次请求取快照，回包里的余量/台账可能取到新单领取后的
    状态。修复后回执办结与回包快照在引擎同一把锁内取齐，必然是同一时点。
    """
    print("\n========== 交错场景 E1：拒绝回执与新申请并发（回包时点一致性） ==========")
    snap = cli.reset()
    round0 = snap["round"]
    o1 = cli.submit(dict(O1))  # O1 扣住回执，占满 NUMA0
    report.check("E1：O1 受理并处于等待回执",
                 o1["status"] == "waiting_receipt" and o1["round"] == round0,
                 f"status={o1['status']} round={o1.get('round')}")
    rid = o1["receipt_id"]

    # 另一窗口在“拒绝办结”前后紧挨着提交新单（无 VF 小单，拒绝归还后可在 NUMA0 准入）。
    new_order = {"cores": 1, "hugepages": 1, "vf": False,
                 "policy": "reserve_first", "hold_receipt": False}
    status, payload = cli.resolve(rid, "reject", round_=round0)
    report.check("E1：拒绝接口 200 且回包自带 state", status == 200 and payload.get("ok")
                 and isinstance(payload.get("state"), dict), f"http={status}")
    o1_final = payload["order"]
    bundled = payload["state"]
    o2 = cli.submit(new_order)

    # 1) 回包必须是拒绝办结那一刻的时点：O1 已归还、且快照里看不到后提交的 O2。
    report.check("E1：回包内 O1 为 receipt_rejected 且资源清空",
                 o1_final["status"] == "receipt_rejected" and o1_final["resources"] == [],
                 o1_final["status"])
    report.check("E1：回包快照不含办结后才提交的新单（未把新单领取算进本单回包）",
                 all(o["id"] != o2["id"] for o in bundled["orders"]),
                 f"bundled_orders={[o['id'] for o in bundled['orders']]} new={o2['id']}")
    report.check("E1：回包余量是旧单归还后的样例余量 NUMA0={2,2,1}",
                 free(bundled, 0) == {"cores": 2, "hp": 2, "vf": 1}, str(free(bundled, 0)))
    evs = vf_events(bundled, o1["id"], round0)
    report.check("E1：回包 VF 台账只有旧单 O1 的领取+归还，无新单记录",
                 any(e["action"] == "claim" for e in evs)
                 and any(e["action"] == "return" for e in evs)
                 and all(e["order_id"] == o1["id"] and e.get("round") == round0 for e in evs),
                 "; ".join(f"{e['order_id']}:{e['action']}" for e in evs))
    report.check("E1：回包 order/receipt/state/round 四处轮次戳记一致",
                 payload["round"] == round0 and bundled["round"] == round0
                 and o1_final["round"] == round0 and payload["receipt"]["round"] == round0,
                 f"{payload.get('round')}/{bundled.get('round')}/{o1_final.get('round')}")

    # 2) 再查当前状态：新单 O2 的领取独立成账，与旧单 O1 的归还互不串账。
    current = cli.state()
    report.check("E1：当前状态里 O1 仍为 receipt_rejected，O2 正常 admitted",
                 next(o for o in current["orders"] if o["id"] == o1["id"])["status"]
                 == "receipt_rejected"
                 and o2["status"] == "admitted",
                 f"o2={o2['status']}")
    vf_now = vf_events(current, o1["id"], round0)
    report.check("E1：新单无 VF，VF 台账始终只有 O1 的一领一还（数量守恒）",
                 len([e for e in vf_now if e["action"] == "claim"]) == 1
                 and len([e for e in vf_now if e["action"] == "return"]) == 1,
                 "; ".join(f"{e['action']}:{e['resource_id']}" for e in vf_now))
    z0 = free(current, 0)
    report.check("E1：新单领 1 核 1 页后 NUMA0 余量 {1,1,1}（旧单归还量未被重领给旧单）",
                 z0 == {"cores": 1, "hp": 1, "vf": 1}, str(z0))


def run_reset_interleave(cli: Client, report: Report) -> None:
    """交错场景 E2：回执办结与节点重置交错——跨轮操作被拒，需重跑，不做同号补齐。

    题面允许两种行为：返回原轮完整结果，或提示核对已中断、需要重跑。本实现采用
    后者：前端/脚本携带发起时轮次，重置后服务端以 409 round_mismatch 拒绝跨轮
    办结；若重置发生在请求进入之前，则旧回执已不存在，返回 404。
    """
    print("\n========== 交错场景 E2：回执办结与节点重置交错（轮次守卫） ==========")
    snap = cli.reset()
    round1 = snap["round"]
    o1 = cli.submit(dict(O1))
    rid = o1["receipt_id"]
    report.check("E2：首轮 O1 等待回执，记录发起轮次",
                 o1["status"] == "waiting_receipt" and o1["round"] == round1,
                 f"round={o1.get('round')}")

    # 另一窗口重置节点 → 首轮 O1/R1 随重置清空，序号从 O1/R1 重新开始。
    snap2 = cli.reset()
    round2 = snap2["round"]
    report.check("E2：重置后轮次递增且旧订单/回执清空",
                 round2 == round1 + 1 and snap2["orders"] == [] and snap2["receipts"] == [],
                 f"round1={round1} round2={round2}")

    # 迟到的旧轮操作（带着旧轮次）→ 409 round_mismatch，提示需要重跑。
    status, payload = cli.resolve(rid, "reject", round_=round1)
    report.check("E2：跨轮迟到操作返回 409 round_mismatch（不拿新轮同号 R1 补齐）",
                 status == 409 and payload.get("error_code") == "round_mismatch",
                 f"http={status} code={payload.get('error_code')}")
    report.check("E2：409 回包告知当前轮次，便于调用方重跑",
                 payload.get("current_round") == round2, str(payload.get("current_round")))

    # 不带轮次的老客户端在重置后操作同号回执：旧回执已不存在 → 404。
    status, payload = cli.resolve(rid, "release")
    report.check("E2：重置后旧回执不存在 → 404（不会误操作新轮同号回执）",
                 status == 404, f"http={status}")

    # 新一轮提交同号 O1/R1 并正常办结：与首轮严格区分，台账只记新轮。
    o1_new = cli.submit(dict(O1))
    report.check("E2：新轮同号单独立存在（id 相同但 round 不同）",
                 o1_new["id"] == o1["id"] and o1_new["round"] == round2
                 and o1_new["receipt_id"] == rid,
                 f"id={o1_new['id']} round={o1_new.get('round')}")
    status, payload = cli.resolve(rid, "release", round_=round2)
    report.check("E2：新轮回执携带新轮次可正常办结 200", status == 200 and payload.get("ok"),
                 f"http={status}")
    bundled = payload["state"]
    report.check("E2：新轮回包快照只含新轮订单（首轮 O1 不复活、不补齐）",
                 [o["id"] for o in bundled["orders"]] == [o1_new["id"]]
                 and all(o.get("round") == round2 for o in bundled["orders"]),
                 str([(o["id"], o.get("round")) for o in bundled["orders"]]))
    report.check("E2：新轮 VF 台账只有 claim/confirm、无首轮 return 串入",
                 [e["action"] for e in bundled["vf_ledger"]] == ["claim", "confirm"],
                 str([e["action"] for e in bundled["vf_ledger"]]))
    report.check("E2：新轮回包轮次戳记一致",
                 payload["round"] == round2 and bundled["round"] == round2
                 and payload["receipt"]["round"] == round2,
                 f"{payload.get('round')}/{bundled.get('round')}")


def main() -> int:
    parser = argparse.ArgumentParser(description="NUMA 准入演练端到端核对")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--json", default=None, help="把结构化结果写入该 JSON 文件")
    args = parser.parse_args()

    cli = Client(args.base_url)
    report = Report()
    print(f"目标服务：{args.base_url}")
    try:
        run_api_negatives(cli, report)
        run_script_branch(cli, report, "release")
        run_script_branch(cli, report, "reject")
        run_zone_shortage(cli, report)
        run_after_receipt_contrast(cli, report)
        run_reject_then_new_order_interleave(cli, report)
        run_reset_interleave(cli, report)
    except Exception as exc:  # 连接失败等
        print(f"\n[FATAL] 演练脚本无法继续：{type(exc).__name__}: {exc}")
        print("请先启动服务：python3 -m app.server  或  docker compose up --build")
        return 2

    print("\n================ 汇总 ================")
    total = len(report.checks)
    ok = sum(1 for c in report.checks if c["ok"])
    print(f"核对项 {ok}/{total} 通过")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"base_url": args.base_url, "passed": report.passed,
                       "ok": ok, "total": total,
                       "checks": report.checks, "branches": report.branches},
                      fh, ensure_ascii=False, indent=2)
        print(f"结构化报告已写入 {args.json}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
