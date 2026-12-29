#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对已有 data/data.json 补打「招标要求」标记并重新渲染 index.html。

用途：新增筛选维度（竞价 / 最低价·询价 / 综合评分）上线时，让全库历史数据立刻可筛，
不必等待下一次完整抓取。纯规则 0 AI 成本。

用法: python3 scripts/backfill_bid_method.py [--enrich N]
  --enrich N  额外对 N 条招标公告抓 ccgp 正文，提取资质匹配（qual_ok）与评标方式，默认 0
"""
import argparse
import importlib.util
import json
import os
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _load_crawler():
    spec = importlib.util.spec_from_file_location("crawler_mod", os.path.join(HERE, "crawler.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--enrich", type=int, default=0,
                    help="额外抓取正文提取资质匹配的公告条数（默认 0，只做标题规则）")
    ap.add_argument("--enrich-workers", type=int, default=4)
    args = ap.parse_args()

    m = _load_crawler()
    data_path = os.path.join(ROOT, "data", "data.json")
    with open(data_path, encoding="utf-8") as f:
        payload = json.load(f)
    items = payload.get("items", [])
    print(f"载入 {len(items)} 条")

    # 1) 标题规则：对全库补 bid_method（已有正文识别结果的不覆盖）
    bm = Counter()
    for it in items:
        if not it.get("bid_method"):
            v = m._extract_bid_method(it.get("title", ""), "")
            if v:
                it["bid_method"] = v
        if it.get("bid_method"):
            bm[it["bid_method"]] += 1
    print("招标要求标记:", dict(bm))

    # 2) 可选：抓正文提取资质匹配（只处理未扫描过的招标类 ccgp 公告）
    if args.enrich > 0:
        todo = [it for it in items
                if it.get("stage") == "招标" and "ccgp.gov.cn" in (it.get("url") or "")
                and not it.get("_qual_scanned")]
        # 优先处理最近的
        todo.sort(key=lambda x: x.get("date", ""), reverse=True)
        todo = todo[:args.enrich]
        print(f"正文提取：待处理 {len(todo)} 条")
        done = m.enrich_bid_requirements(
            todo, max_items=len(todo), workers=args.enrich_workers,
            log=lambda *a: print(*a))
        print(f"正文提取成功 {done} 条")
        qc = Counter(it.get("qual_ok") for it in items if it.get("qual_ok"))
        print("资质判定分布:", dict(qc))

    payload["items"] = items
    with open(data_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    # 3) 重新渲染 index.html
    with open(os.path.join(HERE, "template.html"), encoding="utf-8") as f:
        template = f.read()
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    out = os.path.join(ROOT, "index.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(template.replace("__DATA__", data_json))
    print("已渲染:", out, os.path.getsize(out), "字节")
    print(json.dumps({"total": len(items),
                      "bid_method": dict(bm),
                      "qual_ok": dict(Counter(it.get("qual_ok") for it in items if it.get("qual_ok")))},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
