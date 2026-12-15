#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backfill_ciesco_detail.py — 招商局 ciesco 详情正文补抓（独立慢速串行）。

用法: python3 backfill_ciesco_detail.py [--limit N] [--sleep-min 1.8] [--sleep-max 3.2]
- 读取 data/data.json 中带 _ciesco_meta 的 ciesco 条目
- 串行调用官网详情接口（WAF 签名），成功后写 it["detail"] 并删除 _ciesco_meta
- 写回 data/data.json（随后由 crawler render 段或手动渲染 index.html）
"""
import sys
import os
import json
import time
import random
import hashlib
import urllib.request
import urllib.error

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPT_DIR)
DATA_PATH = os.path.join(ROOT, "data", "data.json")
_BASE = "https://dzzb.ciesco.com.cn"
_DEFAULT_TC = "92d58439-e6aa-42ff-b06a-4d4379a4b36c-78"

_APIS = {
    "1": ("/zsj-menhu-web/gonggao/purchaseNotice/nonTenderDetail",
          "/zsj-menhu-web/gonggao/purchaseNotice/tenderDetail"),
    "2": ("/zsj-menhu-web/gonggao/candidateNotice/nonTenderDetail",
          "/zsj-menhu-web/gonggao/candidateNotice/tenderDetail"),
    "3": ("/zsj-menhu-web/gonggao/resultNotice/nonTenderDetailV3",
          "/zsj-menhu-web/gonggao/resultNotice/tenderDetail"),
    "4": ("/zsj-menhu-web/gonggao/exceptionNotice/nonTenderExceptionDetail",
          "/zsj-menhu-web/gonggao/exceptionNotice/tenderExceptionDetail"),
}


def _detail_text(value, limit=6000):
    import re
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", " ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _fetch_detail_json(path, body, template_config, retries=8, slp=(1.8, 3.2)):
    url = _BASE + path
    last_url = path.split("/")[-1]
    last = None
    for _i in range(retries):
        try:
            now = int(time.time() * 1000)
            concat = str(now) + last_url + template_config
            chars = sorted(concat)[::-1]
            auth = hashlib.md5("".join(chars).encode()).hexdigest()
            payload = json.dumps(body).encode("utf-8")
            req = urllib.request.Request(url, data=payload, method="POST", headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0",
                "Content-Type": "application/json",
                "Referer": _BASE + "/zsj-portal/trade-infomation/detail/purchase-notice",
                "Origin": _BASE,
                "X-Timestamp": str(now),
                "X-Authorization": auth,
            })
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 403:
                time.sleep(random.uniform(*slp))
                continue
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.8 + random.random() * 0.7)
    raise last


def _extract_zbgg(detail):
    out = {}
    zb = detail.get("zbgg") or {}
    out["project_name"] = _detail_text(zb.get("ggName") or zb.get("gcName"))
    out["project_no"] = _detail_text(zb.get("gcBH") or zb.get("bdBH"))
    out["method"] = _detail_text(zb.get("zbFangShiText") or zb.get("caiGouTypeText"))
    out["buyer"] = _detail_text(zb.get("zbrName"))
    out["deadline"] = _detail_text(zb.get("jieZhiTimeText") or zb.get("zuiZhongTouBiaoEndTimeText"))
    out["start_time"] = _detail_text(zb.get("faBuTimeText") or zb.get("kbTimeText"))
    out["contact"] = _detail_text(zb.get("lianXiRen") or zb.get("daiLiLinkManName"))
    out["phone"] = _detail_text(zb.get("lianXiDianHua") or zb.get("daiLiLinkMobile"))
    out["email"] = _detail_text(zb.get("dianZiYouXiang"))
    out["content"] = _detail_text(zb.get("gongShiContent") or zb.get("zbContent") or zb.get("gongGaoContent"))
    out["winner"] = _detail_text(zb.get("zhongBiaoRenName") or zb.get("dbZhongBiaoJieGuoGuid"))
    return {k: v for k, v in out.items() if v}


def _extract_bp_baogao(detail):
    """招标类候选/评标结果公示（zbFangShi=10, gongGaoType=2）：data.bpBaoGao。"""
    import re as _re
    bp = detail.get("bpBaoGao") or {}
    out = {}
    out["project_name"] = _detail_text(bp.get("pbBaoGaoName") or bp.get("bdName"))
    out["project_no"] = _detail_text(bp.get("bdBH"))
    out["method"] = ""
    out["buyer"] = ""
    out["deadline"] = _detail_text(bp.get("gongShiEndTimeText") or _ms_text(bp.get("gongShiEndTime")))
    out["start_time"] = _detail_text(bp.get("gongShiStartTimeText") or _ms_text(bp.get("gongShiStartTime")))
    out["contact"] = ""
    out["phone"] = ""
    out["email"] = ""
    out["content"] = _detail_text(bp.get("gongShiContentZiDingYi") or bp.get("beiZhu") or bp.get("pbBaoGaoName"))
    return {k: v for k, v in out.items() if v}


def _ms_text(ms):
    import datetime
    try:
        ms = int(ms)
        return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _extract_purchase(detail):
    out = {}
    xm = detail.get("xiangMu") or {}
    lb = (xm.get("lsBaoJian") or [{}])[0] or {}
    lx = xm.get("liXiangVO") or {}
    out["project_name"] = _detail_text(xm.get("xiangMuName") or xm.get("gcName"))
    out["project_no"] = _detail_text(lx.get("gcBH") or xm.get("xiangMuBianHao") or lb.get("baoJianBianHao"))
    out["method"] = _detail_text(xm.get("caiGouTypeText") or xm.get("caiGouFangShiText"))
    out["buyer"] = _detail_text(xm.get("caiGouRenName") or xm.get("zbrName") or xm.get("zhaoBiaoRen"))
    out["deadline"] = _detail_text(xm.get("jieZhiTimeText") or xm.get("zuiZhongBaoJiaEndTimeText") or xm.get("jieZhiTime"))
    out["start_time"] = _detail_text(xm.get("faBuTimeText") or xm.get("kaiBiaoTimeText"))
    out["contact"] = _detail_text(xm.get("lianXiRen") or xm.get("lianXiRenName") or lb.get("lianXiRen"))
    out["phone"] = _detail_text(xm.get("lianXiDianHua") or xm.get("lianXiPhone") or lb.get("lianXiDianHua"))
    out["email"] = _detail_text(xm.get("dianZiYouXiang") or lb.get("dianZiYouXiang"))
    out["content"] = _detail_text(lb.get("caiGouContent"))
    out["requirement"] = _detail_text(lb.get("gysZiGeYaoQiu") or xm.get("ziGeYaoQiu"))
    return {k: v for k, v in out.items() if v}


def _extract_candidate(detail):
    out = {}
    jg = detail.get("jieGuo") or {}
    xm = jg.get("xiangMu") or {}
    lx = xm.get("liXiangVO") or {}
    bj = jg.get("baoJian") or {}
    out["project_name"] = _detail_text(jg.get("gongShiName") or xm.get("xiangMuName"))
    out["project_no"] = _detail_text(lx.get("gcBH") or bj.get("baoJianBianHao") or xm.get("xiangMuBianHao"))
    out["method"] = _detail_text(jg.get("caiGouTypeText") or xm.get("caiGouTypeText"))
    out["buyer"] = _detail_text(jg.get("caiGouRenName") or xm.get("caiGouRenName"))
    out["deadline"] = _detail_text(jg.get("gongShiEndTimeText") or jg.get("gongShiEndTime"))
    out["start_time"] = _detail_text(jg.get("gongShiStartTimeText") or jg.get("gongShiStartTime"))
    out["contact"] = _detail_text(jg.get("lianXiRenName") or jg.get("linkManName"))
    out["phone"] = _detail_text(jg.get("lianXiDianHua") or jg.get("linkManMobile"))
    cands = []
    for c in (jg.get("lsGongYingShang") or []):
        nm = _detail_text(c.get("gysName") or c.get("gongYingShangName"))
        if nm:
            cands.append(nm)
    if cands:
        out["cand_text"] = "；".join(cands)
        out["content"] = "成交候选人：" + "；".join(cands)
    return {k: v for k, v in out.items() if v}


def _extract_result(detail):
    out = {}
    jg = detail.get("jieGuo") or {}
    out["project_name"] = _detail_text(jg.get("gongGaoName") or jg.get("gcName"))
    out["project_no"] = _detail_text(jg.get("gcBH") or jg.get("baoJianBianHao"))
    out["method"] = _detail_text(jg.get("caiGouTypeText") or jg.get("caiGouFangShiText"))
    out["buyer"] = _detail_text(jg.get("caiGouRenName") or jg.get("zbrName"))
    out["contact"] = _detail_text(jg.get("linkManName") or jg.get("lianXiRenName"))
    out["phone"] = _detail_text(jg.get("linkManMobile") or jg.get("lianXiDianHua"))
    out["winner"] = _detail_text(jg.get("chengJiaoRenName") or jg.get("zhongBiaoRenName"))
    out["content"] = _detail_text(jg.get("gongGaoContent") or jg.get("chengJiaoNeiRong"))
    out["deadline"] = _detail_text(jg.get("gongShiEndTimeText"))
    return {k: v for k, v in out.items() if v}


def _extract_exception(detail):
    out = {}
    xe = detail.get("xiangMuException") or {}
    out["project_name"] = _detail_text(xe.get("xiangMuName"))
    out["project_no"] = _detail_text(xe.get("xiangMuBianHao") or xe.get("baoJianBianHao"))
    out["method"] = _detail_text(xe.get("caiGouTypeText") or xe.get("caiGouFangShiText"))
    out["contact"] = _detail_text(xe.get("caiGouRenLinkMan") or xe.get("linkManName"))
    out["phone"] = _detail_text(xe.get("caiGouRenLinkPhone") or xe.get("linkManMobile"))
    out["content"] = _detail_text(xe.get("exceptionDesc") or xe.get("zhongZhiYuanYin"))
    out["reason"] = _detail_text(xe.get("exceptionTypeText") or xe.get("zhongZhiLeiXingText"))
    return {k: v for k, v in out.items() if v}


def backfill_one(it, slp):
    meta = it.get("_ciesco_meta") or {}
    gt = str(meta.get("gongGaoType") or "1")
    body = {
        "guid": meta.get("guid"),
        "xinXiLaiYuan": meta.get("xinXiLaiYuan"),
        "banBenHao": meta.get("banBenHao"),
        "zbFangShi": meta.get("zbFangShi"),
        "dataLeiXing": meta.get("dataLeiXing"),
        "gongGaoType": meta.get("gongGaoType"),
    }
    apis = _APIS.get(gt, _APIS["1"])
    detail = None
    last_err = None
    for path in apis:
        try:
            d = _fetch_detail_json(path, body, _DEFAULT_TC, slp=slp)
            if d and d.get("success"):
                detail = d.get("data") or {}
                break
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
    if not detail:
        return False, last_err
    if isinstance(detail, dict) and detail.get("zbgg"):
        out = _extract_zbgg(detail)
    elif isinstance(detail, dict) and detail.get("bpBaoGao"):
        out = _extract_bp_baogao(detail)
    elif gt == "1":
        out = _extract_purchase(detail)
    elif gt == "2":
        out = _extract_candidate(detail)
    elif gt == "3":
        out = _extract_result(detail)
    else:
        out = _extract_exception(detail)
    has_val = any(v for k, v in out.items() if k not in ("content", "requirement") and v)
    if out.get("content") or has_val:
        it["detail"] = out
        it["_detail_ok"] = True
        return True, None
    return False, "no valid fields"


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sleep-min", type=float, default=1.2)
    ap.add_argument("--sleep-max", type=float, default=2.0)
    ap.add_argument("--save-every", type=int, default=25)
    args = ap.parse_args()

    with open(DATA_PATH, encoding="utf-8") as f:
        payload = json.load(f)
    items = payload.get("items", [])
    targets = [it for it in items if it.get("source") == "ciesco" and it.get("_ciesco_meta") and it.get("_ciesco_meta", {}).get("guid")]
    if args.limit > 0:
        targets = targets[:args.limit]
    print(f"[backfill] ciesco 待补详情: {len(targets)} 条", flush=True)
    ok = 0
    fail = 0
    slp = (args.sleep_min, args.sleep_max)
    for i, it in enumerate(targets, 1):
        success, err = backfill_one(it, slp)
        if success:
            ok += 1
            print(f"[{i}/{len(targets)}] OK  {it.get('title','')[:40]}", flush=True)
        else:
            fail += 1
            print(f"[{i}/{len(targets)}] FAIL {it.get('title','')[:40]} err={err}", flush=True)
        # 保持 _ciesco_meta 直到成功后删除；失败保留供重试
        if success:
            it.pop("_ciesco_meta", None)
        time.sleep(random.uniform(*slp))
        if i % args.save_every == 0:
            payload["items"] = items
            with open(DATA_PATH, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            print(f"[backfill] 检查点保存 @ {i} (ok={ok} fail={fail})", flush=True)
    payload["items"] = items
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"[backfill] 完成: 成功 {ok} / 失败 {fail}", flush=True)
    print(f"[backfill] 剩余待补: {len([it for it in items if it.get('source')=='ciesco' and it.get('_ciesco_meta')])}", flush=True)


if __name__ == "__main__":
    main()
